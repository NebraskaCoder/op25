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

#ifndef INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_H
#define INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_H

#include <gnuradio/op25_repeater/api.h>
#include <gnuradio/block.h>

namespace gr {
    namespace op25_repeater {

        /*!
         * \brief Symbol recovery for short DMR base station transmissions
         *
         * Drop-in alternative to op25::fsk4_demod_ff. Rather than converging a
         * tracking loop, symbol timing, frequency offset and deviation are
         * measured directly from each frame sync. Output is delayed so that the
         * measurement also applies to the part of the frame preceding the sync.
         *
         * Input is matched-filtered fm discriminator output, output is one float
         * per symbol nominally at -3, -1, +1, +3.
         */
        class OP25_REPEATER_API dmr_burst_demod_ff : virtual public gr::block
        {
            public:
                typedef std::shared_ptr<dmr_burst_demod_ff> sptr;

                static sptr make(float sample_rate, float symbol_rate);

                virtual void set_rate(float sample_rate, float symbol_rate) = 0;
                virtual void reset() = 0;
        };

    } /* namespace op25_repeater */
} /* namespace gr */

#endif /* INCLUDED_OP25_REPEATER_DMR_BURST_DEMOD_FF_H */
