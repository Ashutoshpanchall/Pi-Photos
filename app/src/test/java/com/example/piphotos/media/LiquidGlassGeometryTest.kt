package com.example.piphotos.media

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class LiquidGlassGeometryTest {
    @Test
    fun playbackUsesATextureOnlyWhenItCanPreserveTheVideoPath() {
        assertTrue(LiquidGlassGeometry.canSampleVideo(33, false, false, false, true))
        assertTrue(LiquidGlassGeometry.canSampleVideo(31, false, false, false, true))
        assertFalse(LiquidGlassGeometry.canSampleVideo(30, false, false, false, true))
        assertFalse(LiquidGlassGeometry.canSampleVideo(33, true, false, false, true))
        assertFalse(LiquidGlassGeometry.canSampleVideo(33, false, true, false, true))
        assertFalse(LiquidGlassGeometry.canSampleVideo(33, false, false, true, true))
        assertFalse(LiquidGlassGeometry.canSampleVideo(33, false, false, false, false))
    }

    @Test
    fun refractionSamplesBeyondTheVisibleShape() {
        assertEquals(24, LiquidGlassGeometry.sampleInset(24f, 200, 80))
        assertEquals(26, LiquidGlassGeometry.sampleInset(36f, 52, 52))
        assertEquals(0, LiquidGlassGeometry.sampleInset(24f, 0, 80))
    }
}
