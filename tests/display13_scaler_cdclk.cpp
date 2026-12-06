#include "kern_display13_clock.hpp"
#include "kern_display13_wm.hpp"
#include <assert.h>
#include <stdio.h>

using Display13WM::scalerFitsCDCLK;

int main() {
    // Verify 1x max CDCLK derivation from Display13Clock::Readout (19.2/38.4 MHz ref -> 652.8 MHz, 24 MHz ref -> 648.0 MHz).
    const auto r19 = Display13Clock::decode(1U << 29, 0xC0000044U, 0x00380518U, 0, Display13Clock::Variant::ADLP);
    assert(r19.status == Display13Clock::Status::Complete);
    const uint64_t maxCdclk = r19.nativeMaxHz() / 2;
    assert(maxCdclk == 652800000ULL);

    const auto r24 = Display13Clock::decode(0U << 29, 0xC0000036U, 0x0038050EU, 0, Display13Clock::Variant::ADLP);
    assert(r24.status == Display13Clock::Status::Complete);
    assert(r24.nativeMaxHz() / 2 == 648000000ULL);

    // 2880x1800 -> 2560x1600 @ 120Hz (552.92 MHz pixel clock -> 699.79 MHz > 652.8 MHz): must reject.
    assert(!scalerFitsCDCLK(2560, 1600, 2880, 1800, 552920000ULL, maxCdclk));

    // 2880x1800 -> 2560x1600 @ 60Hz (276.47 MHz pixel clock -> 349.91 MHz <= 652.8 MHz): must allow.
    assert(scalerFitsCDCLK(2560, 1600, 2880, 1800, 276470000ULL, maxCdclk));

    // 2560x1600 1:1 @ 120Hz (not downscaling): must allow regardless of 1x CDCLK.
    assert(scalerFitsCDCLK(2560, 1600, 2560, 1600, 552920000ULL, maxCdclk));
    assert(scalerFitsCDCLK(2560, 1600, 2560, 1600, 900000000ULL, maxCdclk));

    // Upscaling (e.g. 2048x1280 -> 2560x1600 @ 120Hz): not downscaling, must allow.
    assert(scalerFitsCDCLK(2560, 1600, 2048, 1280, 552920000ULL, maxCdclk));

    // 3360x2100 -> 2560x1600 @ 120Hz (552.92 MHz -> 952.49 MHz > 652.8 MHz): must reject.
    assert(!scalerFitsCDCLK(2560, 1600, 3360, 2100, 552920000ULL, maxCdclk));

    // 3200x2000 -> 2560x1600 @ 120Hz (552.92 MHz -> 863.94 MHz > 652.8 MHz): must reject.
    assert(!scalerFitsCDCLK(2560, 1600, 3200, 2000, 552920000ULL, maxCdclk));

    // Exact 652.8 MHz boundary for 2880x1800 -> 2560x1600 (scale factor 81/64):
    // 652,800,000 * 64 / 81 = 515,792,592.5925...
    assert(scalerFitsCDCLK(2560, 1600, 2880, 1800, 515792592ULL, maxCdclk));
    assert(!scalerFitsCDCLK(2560, 1600, 2880, 1800, 515792593ULL, maxCdclk));

    // Exact equality boundary (3/2 horizontal downscale): 652,800,000 * 2 / 3 = 435,200,000 Hz.
    assert(scalerFitsCDCLK(2560, 1600, 3840, 1600, 435200000ULL, maxCdclk));
    assert(!scalerFitsCDCLK(2560, 1600, 3840, 1600, 435200001ULL, maxCdclk));

    // Mixed axis (horizontal upscale + vertical downscale): upscale axis must clamp to 1.0, not < 1.0.
    assert(scalerFitsCDCLK(2560, 1600, 2000, 2400, 435200000ULL, maxCdclk));
    assert(!scalerFitsCDCLK(2560, 1600, 2000, 2400, 435200001ULL, maxCdclk));

    // Invalid / zero parameters during downscaling must reject safely.
    assert(!scalerFitsCDCLK(0, 1600, 2880, 1800, 276470000ULL, maxCdclk));
    assert(!scalerFitsCDCLK(2560, 0, 2880, 1800, 276470000ULL, maxCdclk));
    assert(!scalerFitsCDCLK(2560, 1600, 2880, 1800, 276470000ULL, 0));

    // Large values must not overflow 128-bit arithmetic.
    assert(!scalerFitsCDCLK(2560, 1600, 16384, 16384, 2000000000ULL, maxCdclk));
    assert(scalerFitsCDCLK(16384, 16384, 16384, 16384, 2000000000ULL, maxCdclk));

    puts("Display13 scaler CDCLK tests passed");
    return 0;
}
