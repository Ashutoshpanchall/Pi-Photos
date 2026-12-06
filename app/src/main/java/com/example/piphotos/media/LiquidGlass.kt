package com.example.piphotos.media

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ColorFilter
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.PixelFormat
import android.graphics.Rect
import android.graphics.RectF
import android.graphics.RenderEffect
import android.graphics.RenderNode
import android.graphics.RuntimeShader
import android.graphics.Shader
import android.graphics.drawable.Drawable
import android.os.Build
import android.util.Log
import android.view.View
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import androidx.core.graphics.ColorUtils
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.doOnAttach
import com.example.piphotos.R
import com.example.piphotos.ResponsiveScrollView
import com.example.piphotos.ThemeManager
import com.example.piphotos.WindowInsetsHelper

internal enum class GlassStyle { LENS, NAVIGATION, TOP_EDGE }

/** Drawn as a background so the controls, ripples and accessibility tree remain native. */
internal object LiquidGlass {
    fun apply(
        view: View,
        backdrop: GlassBackdrop? = null,
        radiusDp: Float = 24f,
        viewer: Boolean = false,
        style: GlassStyle = GlassStyle.LENS,
    ) {
        applyTo(view, backdrop, backdrop?.contentNode, radiusDp, viewer, style)
    }

    fun navigationScrim(dark: Boolean): Int = if (dark) 0xC20A101C.toInt() else 0xC2F8FAFC.toInt()

    fun applySection(header: View, scroll: ResponsiveScrollView) {
        applyTo(header, scroll, scroll.enableGlassCapture(), 0f, viewer = false, style = GlassStyle.TOP_EDGE)
        insetHeaderControls(header)
        header.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ ->
            val inset = header.bottom
            if (inset != scroll.paddingTop) {
                scroll.setPadding(scroll.paddingLeft, inset, scroll.paddingRight, scroll.paddingBottom)
            }
        }
    }

    fun insetHeaderControls(vararg controls: View) {
        for (control in controls) {
            val padding = control.paddingTop
            val originalHeight = control.layoutParams.height
            fun applyInset(top: Int) {
                if (control.paddingTop == padding + top) return
                control.setPadding(control.paddingLeft, padding + top, control.paddingRight, control.paddingBottom)
                if (originalHeight > 0) {
                    control.layoutParams = control.layoutParams.apply { height = originalHeight + top }
                }
            }
            applyInset(WindowInsetsHelper.getStatusBarHeight(control.context))
            ViewCompat.setOnApplyWindowInsetsListener(control) { _, insets ->
                applyInset(insets.getInsets(WindowInsetsCompat.Type.statusBars() or WindowInsetsCompat.Type.displayCutout()).top)
                insets
            }
            control.doOnAttach { ViewCompat.requestApplyInsets(it) }
        }
    }

    private fun applyTo(view: View, backdrop: View?, node: RenderNode?, radiusDp: Float, viewer: Boolean, style: GlassStyle) {
        val context = view.context
        val density = context.resources.displayMetrics.density
        val dark = viewer || ThemeManager.isDarkMode(context)
        val baseColor = ContextCompat.getColor(context, if (viewer) R.color.black else R.color.bg_page)
        val surface = if (viewer) Color.rgb(19, 23, 33) else ContextCompat.getColor(context, R.color.surface_card)
        val left = view.paddingLeft
        val top = view.paddingTop
        val right = view.paddingRight
        val bottom = view.paddingBottom
        view.background = GlassDrawable(view, backdrop, node, radiusDp * density, density, dark, baseColor, surface, style)
        view.setPadding(left, top, right, bottom)
    }
}

private class GlassDrawable(
    private val view: View,
    private val backdrop: View?,
    private val node: RenderNode?,
    private val radius: Float,
    private val density: Float,
    private val dark: Boolean,
    private val baseColor: Int,
    private val surfaceColor: Int,
    private val style: GlassStyle,
) : Drawable() {
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val shape = RectF()
    private val clip = Path()
    private var corner = 0f
    private var renderer: GlassRenderer? = null
    private var topScrim: Shader? = null

    override fun onBoundsChange(bounds: Rect) {
        shape.set(bounds)
        corner = if (style == GlassStyle.TOP_EDGE) 0f else
            minOf(radius, minOf(shape.width(), shape.height()) / 2f).coerceAtLeast(0f)
        clip.rewind()
        clip.addRoundRect(shape, corner, corner, Path.Direction.CW)
        if (style == GlassStyle.TOP_EDGE && !bounds.isEmpty) {
            val edgeColor = ColorUtils.setAlphaComponent(baseColor, 249)
            topScrim = LinearGradient(
                0f, shape.top, 0f, shape.bottom,
                intArrayOf(edgeColor, edgeColor, ColorUtils.setAlphaComponent(baseColor, 0)),
                floatArrayOf(0f, 0.77f, 1f), Shader.TileMode.CLAMP,
            )
        }
    }

    override fun draw(canvas: Canvas) {
        if (bounds.isEmpty) return
        val source = backdrop
        val live = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && canvas.isHardwareAccelerated &&
            source != null && source.isAttachedToWindow && node?.hasDisplayList() == true
        ) {
            val glass = renderer ?: GlassRenderer(source, view, density, baseColor, dark, style).also { renderer = it }
            val checkpoint = canvas.save()
            canvas.clipPath(clip)
            glass.draw(canvas, node, bounds, corner)
            canvas.restoreToCount(checkpoint)
            true
        } else {
            false
        }
        paint.style = Paint.Style.FILL
        paint.shader = topScrim
        paint.color = when (style) {
            GlassStyle.TOP_EDGE -> Color.WHITE
            GlassStyle.NAVIGATION -> LiquidGlass.navigationScrim(dark)
            GlassStyle.LENS -> if (live) {
                if (dark) 0x61101521 else 0x76FFFFFF
            } else {
                ColorUtils.setAlphaComponent(surfaceColor, if (dark) 231 else 246)
            }
        }
        canvas.drawRoundRect(shape, corner, corner, paint)
        paint.shader = null
        if (style == GlassStyle.TOP_EDGE) return
        paint.style = Paint.Style.STROKE
        paint.strokeWidth = density * 0.75f
        paint.color = if (dark) 0x52E5EEFF else 0x3B596F91
        canvas.drawRoundRect(shape, corner, corner, paint)
    }

    override fun setAlpha(alpha: Int) = Unit
    override fun setColorFilter(colorFilter: ColorFilter?) = Unit
    @Deprecated("Deprecated by Android")
    override fun getOpacity(): Int = PixelFormat.TRANSLUCENT
}

@RequiresApi(Build.VERSION_CODES.S)
private class GlassRenderer(
    private val backdrop: View,
    private val host: View,
    private val density: Float,
    private val baseColor: Int,
    private val dark: Boolean,
    private val style: GlassStyle,
) {
    private val patch = RenderNode("Liquid glass region")
    private val sourcePosition = IntArray(2)
    private val hostPosition = IntArray(2)
    private val blurRadius = (if (style == GlassStyle.TOP_EDGE) 9f else 3f) * density
    private val blur = RenderEffect.createBlurEffect(blurRadius, blurRadius, Shader.TileMode.CLAMP)
    private var patchWidth = 0
    private var patchHeight = 0
    private var lastCorner = -1f
    private var sampleX = Int.MIN_VALUE
    private var sampleY = Int.MIN_VALUE

    fun draw(canvas: Canvas, source: RenderNode, bounds: Rect, corner: Float) {
        val inset = LiquidGlassGeometry.sampleInset(maxOf(corner, blurRadius), bounds.width(), bounds.height())
        val width = bounds.width() + 2 * inset
        val height = bounds.height() + 2 * inset
        backdrop.getLocationInWindow(sourcePosition)
        host.getLocationInWindow(hostPosition)
        val x = sourcePosition[0] - hostPosition[0] - bounds.left + inset
        val y = sourcePosition[1] - hostPosition[1] - bounds.top + inset
        if (patchWidth != width || patchHeight != height || lastCorner != corner) {
            patchWidth = width
            patchHeight = height
            lastCorner = corner
            patch.setPosition(0, 0, width, height)
            patch.setRenderEffect(
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    if (style == GlassStyle.TOP_EDGE) {
                        GlassShader.scrollEdge(bounds.height(), inset, blur)
                    } else {
                        GlassShader.effect(width, height, corner, inset, density, dark) ?: blur
                    }
                } else {
                    blur
                }
            )
            patch.discardDisplayList()
        }
        if (!patch.hasDisplayList() || sampleX != x || sampleY != y) {
            sampleX = x
            sampleY = y
            val recording = patch.beginRecording()
            try {
                recording.drawColor(baseColor)
                recording.translate(x.toFloat(), y.toFloat())
                recording.drawRenderNode(source)
            } finally {
                patch.endRecording()
            }
        }
        val checkpoint = canvas.save()
        canvas.translate((bounds.left - inset).toFloat(), (bounds.top - inset).toFloat())
        canvas.drawRenderNode(patch)
        canvas.restoreToCount(checkpoint)
    }
}

@RequiresApi(Build.VERSION_CODES.TIRAMISU)
private object GlassShader {
    fun scrollEdge(height: Int, inset: Int, blur: RenderEffect): RenderEffect {
        return try {
            val mask = RuntimeShader("""
                uniform shader backdrop;
                uniform float bottom, fadeStart;
                half4 main(float2 p) {
                    return backdrop.eval(p) * half(1.0 - smoothstep(fadeStart, bottom, p.y));
                }
            """.trimIndent())
            mask.setFloatUniform("bottom", (height + inset).toFloat())
            mask.setFloatUniform("fadeStart", inset + height * 0.77f)
            RenderEffect.createChainEffect(RenderEffect.createRuntimeShaderEffect(mask, "backdrop"), blur)
        } catch (exception: IllegalArgumentException) {
            Log.w("LiquidGlass", "Falling back to a defined scroll edge", exception)
            blur
        }
    }

    fun effect(width: Int, height: Int, corner: Float, inset: Int, density: Float, dark: Boolean): RenderEffect? {
        return try {
            val shader = RuntimeShader(SOURCE)
            shader.setFloatUniform("center", width / 2f, height / 2f)
            shader.setFloatUniform("halfSize", width / 2f - inset, height / 2f - inset)
            shader.setFloatUniform("radius", corner.coerceAtLeast(1f))
            shader.setFloatUniform("density", density)
            shader.setFloatUniform("shade", if (dark) 0.79f else 0.98f)
            RenderEffect.createRuntimeShaderEffect(shader, "backdrop")
        } catch (exception: IllegalArgumentException) {
            Log.w("LiquidGlass", "Falling back to backdrop blur", exception)
            null
        }
    }

    // Spherical refraction from the approved preview, extended across a rounded rectangle.
    private const val SOURCE = """
        uniform shader backdrop;
        uniform float2 center, halfSize;
        uniform float radius, density, shade;

        float distanceToEdge(float2 point) {
            float2 q = abs(point) - halfSize + radius;
            return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - radius;
        }

        float2 lensPosition(float2 point, float3 normal, float ior) {
            float3 ray = refract(float3(0.0, 0.0, -1.0), normal, 1.0 / ior);
            return point + ray.xy * radius * 1.20;
        }

        half4 main(float2 point) {
            float2 local = point - center;
            float d = distanceToEdge(local);
            if (d > density) return half4(0.0);
            float radial = clamp(1.0 + d / radius, 0.0, 1.0);
            float z = sqrt(1.0 - radial * radial);
            float2 gradient = float2(
                distanceToEdge(local + float2(1.0, 0.0)) - distanceToEdge(local - float2(1.0, 0.0)),
                distanceToEdge(local + float2(0.0, 1.0)) - distanceToEdge(local - float2(0.0, 1.0))
            );
            float2 direction = gradient / max(length(gradient), 0.001);
            float3 normal = normalize(float3(direction * radial, max(z, 0.04)));
            float2 sampleAt = lensPosition(point, normal, 1.5);
            half3 color = half3(backdrop.eval(lensPosition(point, normal, 1.40)).r,
                                backdrop.eval(sampleAt).g,
                                backdrop.eval(lensPosition(point, normal, 1.60)).b);
            float2 soft = float2(1.25 * density, 0.0);
            half3 diffuse = (backdrop.eval(sampleAt + soft.xy).rgb + backdrop.eval(sampleAt - soft.xy).rgb +
                             backdrop.eval(sampleAt + soft.yx).rgb + backdrop.eval(sampleAt - soft.yx).rgb) * 0.25;
            color = mix(color, diffuse, 0.34) * half(shade * mix(1.0, 0.84, radial * radial));
            float specular = pow(max(dot(normal, normalize(float3(-0.45, -0.65, 0.60))), 0.0), 40.0);
            float fresnel = pow(1.0 - z, 3.0);
            color += half3(0.90, 0.96, 1.0) * half(specular * 0.45 + fresnel * 0.30);
            return half4(clamp(color, 0.0, 1.0), 1.0);
        }
    """
}
