package com.example.piphotos

import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Rect
import android.content.res.Configuration
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.PixelCopy
import android.view.View
import android.widget.FrameLayout
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.core.content.ContextCompat
import androidx.core.graphics.ColorUtils
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.example.piphotos.media.GlassBackdrop
import com.example.piphotos.media.LiquidGlass
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.roundToInt
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith

@RunWith(AndroidJUnit4::class)
class LiquidGlassRenderTest {
    @Test
    fun photoAndAlbumControlsAreBelowTheStatusBar() {
        assumeTrue(Build.VERSION.SDK_INT >= 33)
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val packageName = instrumentation.targetContext.packageName
        instrumentation.uiAutomation.grantRuntimePermission(packageName, android.Manifest.permission.READ_MEDIA_IMAGES)
        instrumentation.uiAutomation.grantRuntimePermission(packageName, android.Manifest.permission.READ_MEDIA_VIDEO)
        val original = ThemeManager.getThemeMode(instrumentation.targetContext)
        try {
            for (mode in listOf(ThemeManager.THEME_LIGHT, ThemeManager.THEME_DARK)) {
                instrumentation.runOnMainSync { ThemeManager.setThemeMode(instrumentation.targetContext, mode) }
                checkToolbarPositions(dark = mode == ThemeManager.THEME_DARK)
            }
        } finally {
            instrumentation.runOnMainSync { ThemeManager.setThemeMode(instrumentation.targetContext, original) }
        }
    }

    private fun checkToolbarPositions(dark: Boolean) {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { it.findViewById<View>(R.id.navigation_photos).performClick() }
            instrumentation.waitForIdleSync()
            scenario.onActivity { activity ->
                val nightMode = activity.resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK
                assertEquals(if (dark) Configuration.UI_MODE_NIGHT_YES else Configuration.UI_MODE_NIGHT_NO, nightMode)
                assertBelowStatusBar(activity.findViewById(R.id.topTimelineHeader))
                assertBelowStatusBar(activity.findViewById(R.id.btnTimelineSearch))
                activity.findViewById<View>(R.id.navigation_folders).performClick()
            }
            instrumentation.waitForIdleSync()
            scenario.onActivity { activity ->
                val title = activity.findViewById<View>(R.id.titleAlbums)
                val action = activity.findViewById<View>(R.id.btnNewAlbum)
                assertBelowStatusBar(title)
                assertBelowStatusBar(action)
                assertTrue("Album title should start near the leading edge", title.left < action.left / 2)
            }
        }
    }

    private fun assertBelowStatusBar(control: View) {
        val insets = checkNotNull(ViewCompat.getRootWindowInsets(control))
        val top = insets.getInsets(WindowInsetsCompat.Type.statusBars() or WindowInsetsCompat.Type.displayCutout()).top
        assumeTrue(top > 0)
        val point = IntArray(2)
        control.getLocationInWindow(point)
        assertTrue("Control at ${point[1]}px overlaps the ${top}px status inset", point[1] >= top)
    }

    @Test
    fun navigationInkIsReadableOverBothExtremesOfTheBackdrop() {
        val context = ApplicationProvider.getApplicationContext<android.content.Context>()
        for (dark in listOf(false, true)) {
            val config = Configuration(context.resources.configuration)
            config.uiMode = if (dark) Configuration.UI_MODE_NIGHT_YES else Configuration.UI_MODE_NIGHT_NO
            val themed = context.createConfigurationContext(config)
            for (backdrop in listOf(Color.WHITE, Color.BLACK)) {
                val surface = ColorUtils.compositeColors(LiquidGlass.navigationScrim(dark), backdrop)
                for (ink in listOf(R.color.nav_selected, R.color.nav_unselected)) {
                    assertTrue(ColorUtils.calculateContrast(ContextCompat.getColor(themed, ink), surface) >= 4.5)
                }
            }
        }
    }

    @Test
    fun fixedGlassSamplesTheUpdatedHardwareBackdrop() {
        assumeTrue(Build.VERSION.SDK_INT >= 33)
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            lateinit var backdropContent: View
            lateinit var glass: View
            scenario.onActivity { activity ->
                val root = FrameLayout(activity)
                val backdrop = GlassBackdrop(activity)
                backdropContent = View(activity)
                backdrop.addView(backdropContent, FrameLayout.LayoutParams(-1, -1))
                root.addView(backdrop, FrameLayout.LayoutParams(-1, -1))
                glass = View(activity)
                val dp = activity.resources.displayMetrics.density
                root.addView(glass, FrameLayout.LayoutParams(
                    (180 * dp).roundToInt(), (72 * dp).roundToInt(), Gravity.CENTER,
                ))
                LiquidGlass.apply(glass, backdrop, viewer = true)
                activity.setContentView(root)
            }

            val blue = sample(scenario, glass) { backdropContent.setBackgroundColor(Color.BLUE) }
            val red = sample(scenario, glass) { backdropContent.setBackgroundColor(Color.RED) }
            assertTrue(Color.blue(blue) > Color.red(blue) + 35)
            assertTrue(Color.red(red) > Color.blue(red) + 35)
        }
    }

    private fun sample(scenario: ActivityScenario<MainActivity>, glass: View, update: () -> Unit): Int {
        val copied = CountDownLatch(1)
        val bitmap = Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888)
        var result = PixelCopy.ERROR_UNKNOWN
        scenario.onActivity { activity ->
            assertTrue(glass.isHardwareAccelerated)
            glass.viewTreeObserver.registerFrameCommitCallback {
                val location = IntArray(2)
                glass.getLocationInWindow(location)
                val x = location[0] + glass.width / 2
                val y = location[1] + glass.height / 2
                PixelCopy.request(activity.window, Rect(x, y, x + 1, y + 1), bitmap, { status ->
                    result = status
                    copied.countDown()
                }, Handler(Looper.getMainLooper()))
            }
            update()
        }
        assertTrue("Timed out copying the glass frame", copied.await(8, TimeUnit.SECONDS))
        assertEquals(PixelCopy.SUCCESS, result)
        return bitmap.getPixel(0, 0).also { bitmap.recycle() }
    }
}
