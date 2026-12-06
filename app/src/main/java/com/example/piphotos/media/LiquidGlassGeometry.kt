package com.example.piphotos.media

import kotlin.math.ceil

internal object LiquidGlassGeometry {
    fun sampleInset(radius: Float, width: Int, height: Int): Int =
        ceil(radius.coerceIn(0f, minOf(width, height).coerceAtLeast(0) / 2f)).toInt()

    fun canSampleVideo(
        sdk: Int,
        hdr: Boolean,
        protectedContent: Boolean,
        lowRam: Boolean,
        hardwareAccelerated: Boolean,
    ): Boolean = sdk >= 31 && !hdr && !protectedContent && !lowRam && hardwareAccelerated
}
