package com.example.piphotos

import android.content.Context
import android.graphics.Canvas
import android.graphics.RenderNode
import android.os.Build
import android.util.AttributeSet
import androidx.core.widget.NestedScrollView
import com.example.piphotos.media.recordGlassContent

/**
 * Ultra-responsive NestedScrollView that eliminates Android's default 100-180ms tap delay.
 *
 * Overrides `shouldDelayChildPressedState()` to return `false`, ensuring that all child
 * buttons, photo tiles, cards, and interactive rows receive touch down and click events
 * instantly without requiring the user to hold their finger down or risk missed taps.
 */
class ResponsiveScrollView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : NestedScrollView(context, attrs, defStyleAttr) {

    override fun shouldDelayChildPressedState(): Boolean = false

    private var glassNode: RenderNode? = null

    internal fun enableGlassCapture(): RenderNode? {
        if (glassNode == null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            glassNode = RenderNode("Scrolling glass backdrop")
        }
        return glassNode
    }

    override fun dispatchDraw(canvas: Canvas) {
        if (glassNode == null || !canvas.isHardwareAccelerated) {
            super.dispatchDraw(canvas)
            return
        }
        val checkpoint = canvas.save()
        canvas.translate(scrollX.toFloat(), scrollY.toFloat())
        recordGlassContent(glassNode, canvas, width, height) { recording ->
            recording.translate(-scrollX.toFloat(), -scrollY.toFloat())
            super.dispatchDraw(recording)
        }
        canvas.restoreToCount(checkpoint)
    }

    override fun onDetachedFromWindow() {
        glassNode?.discardDisplayList()
        super.onDetachedFromWindow()
    }
}

