package com.example.piphotos.media

import android.content.Context
import android.graphics.Canvas
import android.graphics.RenderNode
import android.os.Build
import android.util.AttributeSet
import android.widget.FrameLayout

/** Records the content layer once so sibling glass surfaces can sample it on the GPU. */
class GlassBackdrop @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : FrameLayout(context, attrs) {
    internal val contentNode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        RenderNode("Glass backdrop")
    } else {
        null
    }

    override fun dispatchDraw(canvas: Canvas) {
        recordGlassContent(contentNode, canvas, width, height) { super.dispatchDraw(it) }
    }

    override fun onDetachedFromWindow() {
        contentNode?.discardDisplayList()
        super.onDetachedFromWindow()
    }
}

internal inline fun recordGlassContent(
    node: RenderNode?,
    canvas: Canvas,
    width: Int,
    height: Int,
    draw: (Canvas) -> Unit,
) {
    if (node == null || !canvas.isHardwareAccelerated || width == 0 || height == 0) {
        draw(canvas)
        return
    }
    node.setPosition(0, 0, width, height)
    val recording = node.beginRecording()
    try {
        draw(recording)
    } finally {
        node.endRecording()
    }
    canvas.drawRenderNode(node)
}
