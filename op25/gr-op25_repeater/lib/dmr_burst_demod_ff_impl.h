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

#ifndef INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_IMPL_H
#define INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_IMPL_H

#include <gnuradio/op25_repeater/dmr_burst_demod_ff.h>
#include <gnuradio/filter/mmse_fir_interpolator_ff.h>
#include <gnuradio/thread/thread.h>
#include <cstdint>
#include <vector>

namespace gr {
    namespace op25_repeater {

        class dmr_burst_demod_ff_impl : public dmr_burst_demod_ff
        {
            private:
                static const int SYNC_SYMS = 24;        // length of frame sync
                static const int SYNC_POS  = 66;        // symbols in frame before the sync
                static const int DELAY     = SYNC_POS + SYNC_SYMS + 4;
                static const size_t HIST   = 8192;      // sample history (power of 2)

                double d_sps;                           // samples per symbol
                float  d_sync[SYNC_SYMS];               // zero-mean BS voice sync; BS data sync is its inverse
                float  d_sync_mean;
                float  d_sync_ss;                       // sum of squares
                int    d_sync_idx[SYNC_SYMS];           // sample offsets of the sync symbols
                std::vector<float> d_hist;              // stored twice so that reads are always contiguous
                std::vector<float> d_corr;              // correlation history, for peak interpolation
                uint64_t d_n;                           // samples received
                double   d_next;                        // time of next output symbol, in samples
                bool     d_locked;
                uint64_t d_last_sync;
                float    d_offset, d_gain;

                bool     d_peak_valid;                  // sync candidate being tracked
                uint64_t d_peak_n;
                float    d_peak_rho, d_peak_offset, d_peak_gain;

                gr::filter::mmse_fir_interpolator_ff d_interp;
                gr::thread::mutex d_mutex;

                void configure(float sample_rate, float symbol_rate);
                const float* hist(uint64_t n) const { return &d_hist[n & (HIST - 1)]; }
                void search();
                void accept_sync();

            public:
                dmr_burst_demod_ff_impl(float sample_rate, float symbol_rate);
                ~dmr_burst_demod_ff_impl();

                void set_rate(float sample_rate, float symbol_rate);
                void reset();
                void forecast(int noutput_items, gr_vector_int &ninput_items_required);
                int general_work(int noutput_items,
                        gr_vector_int &ninput_items,
                        gr_vector_const_void_star &input_items,
                        gr_vector_void_star &output_items);
        };

    } /* namespace op25_repeater */
} /* namespace gr */

#endif /* INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_IMPL_H */
