/* -*- c++ -*- */
/*
 * DMR burst demodulator
 *
 * This file is part of OP25
 *
 * This is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 3, or (at your option)
 * any later version.
 *
 * This software is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this software; see the file COPYING.  If not, write to
 * the Free Software Foundation, Inc., 51 Franklin Street,
 * Boston, MA 02110-1301, USA.
 */

#ifdef HAVE_CONFIG_H
#include "config.h"
#endif

#include "dmr_burst_demod_ff_impl.h"
#include "frame_sync_magics.h"
#include <gnuradio/io_signature.h>
#include <algorithm>
#include <cmath>

namespace gr {
    namespace op25_repeater {

        static const float RHO_ACQUIRE = 0.90;  // normalized correlation needed for a new sync
        static const float RHO_TRACK   = 0.80;  // ditto, where a sync is expected
        static const float GAIN_MIN    = 0.60;  // plausible deviation relative to nominal
        static const float GAIN_MAX    = 1.60;
        static const float SMOOTHING   = 0.30;  // weight of new measurements during a transmission
        static const float SYMBOL_MAX  = 3.5;   // slicer misreads anything over 4
        static const int   FRAME_SYMS  = 144;
        static const int   LOCK_SYMS   = 4800;  // forget timing this long after the last sync

        dmr_burst_demod_ff::sptr
        dmr_burst_demod_ff::make(float sample_rate, float symbol_rate)
        {
            return gnuradio::get_initial_sptr
                (new dmr_burst_demod_ff_impl(sample_rate, symbol_rate));
        }

        dmr_burst_demod_ff_impl::dmr_burst_demod_ff_impl(float sample_rate, float symbol_rate)
            : gr::block("dmr_burst_demod_ff",
                    io_signature::make(1, 1, sizeof(float)),
                    io_signature::make(1, 1, sizeof(float))),
            d_hist(2 * HIST, 0.0),
            d_corr(HIST, 0.0)
        {
            configure(sample_rate, symbol_rate);
        }

        dmr_burst_demod_ff_impl::~dmr_burst_demod_ff_impl()
        {
        }

        void
        dmr_burst_demod_ff_impl::configure(float sample_rate, float symbol_rate)
        {
            d_sps = sample_rate / symbol_rate;
            d_sync_mean = 0;
            for (int i = 0; i < SYNC_SYMS; i++) {
                int dibit = (DMR_BS_VOICE_SYNC_MAGIC >> (2 * (SYNC_SYMS - 1 - i))) & 3;
                d_sync[i] = (dibit == 1) ? 3 : -3;      // frame syncs only use the outer symbols
                d_sync_mean += d_sync[i] / SYNC_SYMS;
                d_sync_idx[i] = lround(i * d_sps);
            }
            d_sync_ss = 0;
            for (int i = 0; i < SYNC_SYMS; i++) {
                d_sync[i] -= d_sync_mean;
                d_sync_ss += d_sync[i] * d_sync[i];
            }
            d_n = HIST;                                 // history starts out as silence
            d_next = d_n - DELAY * d_sps;
            std::fill(d_hist.begin(), d_hist.end(), 0.0);
            std::fill(d_corr.begin(), d_corr.end(), 0.0);
            d_locked = false;
            d_last_sync = 0;
            d_offset = 0.0;
            d_gain = 1.0;
            d_peak_valid = false;
        }

        void
        dmr_burst_demod_ff_impl::set_rate(float sample_rate, float symbol_rate)
        {
            gr::thread::scoped_lock lock(d_mutex);
            configure(sample_rate, symbol_rate);
        }

        void
        dmr_burst_demod_ff_impl::reset()
        {
            gr::thread::scoped_lock lock(d_mutex);
            d_locked = false;
            d_peak_valid = false;
        }

        // Look for a frame sync whose last symbol is the most recent sample
        void
        dmr_burst_demod_ff_impl::search()
        {
            const uint64_t end = d_n - 1;
            const float* x = hist(end - d_sync_idx[SYNC_SYMS - 1]);
            float sum = 0, ss = 0, xc = 0;
            for (int i = 0; i < SYNC_SYMS; i++) {
                float v = x[d_sync_idx[i]];
                sum += v;
                ss  += v * v;
                xc  += v * d_sync[i];
            }
            float mean = sum / SYNC_SYMS;
            float var  = ss - sum * mean;
            float rho  = (var > 1e-6) ? fabsf(xc) / sqrtf(var * d_sync_ss) : 0;
            float gain = fabsf(xc) / d_sync_ss;
            d_corr[end & (HIST - 1)] = rho;

            if (d_peak_valid && (end - d_peak_n) > (uint64_t)ceil(d_sps)) {
                accept_sync();                          // nothing better turned up within a symbol
                d_peak_valid = false;
            }

            float threshold = RHO_ACQUIRE;
            if (d_locked) {
                double frames = (end - (double)d_last_sync) / (FRAME_SYMS * d_sps);
                if (fabs(frames - round(frames)) * FRAME_SYMS < 1.0)
                    threshold = RHO_TRACK;
            }
            if (rho > threshold && gain > GAIN_MIN && gain < GAIN_MAX && (!d_peak_valid || rho > d_peak_rho)) {
                d_peak_valid  = true;
                d_peak_n      = end;
                d_peak_rho    = rho;
                d_peak_gain   = gain;
                d_peak_offset = mean - ((xc > 0) ? gain : -gain) * d_sync_mean;
            }
        }

        // Adjust symbol timing, frequency offset and deviation to match the sync just found
        void
        dmr_burst_demod_ff_impl::accept_sync()
        {
            float a = d_corr[(d_peak_n - 1) & (HIST - 1)];
            float b = d_corr[d_peak_n & (HIST - 1)];
            float c = d_corr[(d_peak_n + 1) & (HIST - 1)];
            float curve = a - 2 * b + c;
            double t = d_peak_n;                        // time of last sync symbol
            if (curve < -1e-9)
                t += std::max(-0.5f, std::min(0.5f, 0.5f * (a - c) / curve));

            double err = (t - d_next) / d_sps;          // timing error in symbols
            err -= round(err);
            if (d_locked && fabs(err) < 0.3) {          // transmission continues
                d_next   += SMOOTHING * err * d_sps;
                d_offset += SMOOTHING * (d_peak_offset - d_offset);
                d_gain   += SMOOTHING * (d_peak_gain - d_gain);
            } else {
                d_next   += err * d_sps;
                d_offset  = d_peak_offset;
                d_gain    = d_peak_gain;
            }
            d_locked = true;
            d_last_sync = d_peak_n;
        }

        void
        dmr_burst_demod_ff_impl::forecast(int noutput_items, gr_vector_int &ninput_items_required)
        {
            ninput_items_required[0] = std::max(1, (int)(noutput_items * d_sps));
        }

        int
        dmr_burst_demod_ff_impl::general_work(int noutput_items,
                gr_vector_int &ninput_items,
                gr_vector_const_void_star &input_items,
                gr_vector_void_star &output_items)
        {
            gr::thread::scoped_lock lock(d_mutex);
            const float *in = (const float *)input_items[0];
            float *out = (float *)output_items[0];
            int consumed = 0, produced = 0;

            while (consumed < ninput_items[0] && produced < noutput_items) {
                float v = std::isfinite(in[consumed]) ? in[consumed] : 0;
                d_hist[d_n & (HIST - 1)] = v;
                d_hist[(d_n & (HIST - 1)) + HIST] = v;
                d_n++;
                consumed++;

                search();
                if (d_locked && (d_n - d_last_sync) > LOCK_SYMS * d_sps)
                    d_locked = false;

                if (d_next + DELAY * d_sps <= d_n) {    // at most one symbol per sample
                    uint64_t whole = (uint64_t)d_next;
                    // interpolate() yields the value mu past the 4th sample it is given
                    float s = d_interp.interpolate(hist(whole - 3), d_next - whole);
                    s = (s - d_offset) / d_gain;
                    out[produced++] = std::max(-SYMBOL_MAX, std::min(SYMBOL_MAX, s));
                    d_next += d_sps;
                }
            }
            consume_each(consumed);
            return produced;
        }

    } /* namespace op25_repeater */
} /* namespace gr */
