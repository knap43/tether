package dev.tether.app

import android.content.pm.ActivityInfo
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.addCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.google.android.material.button.MaterialButton
import com.google.android.material.progressindicator.CircularProgressIndicator
import com.google.android.material.slider.Slider
import dev.tether.R
import java.util.Locale

/**
 * The phone playing a computer's film or music. A film fills the screen, its controls a tap away, and
 * pauses when the screen is left; music gets a plain player and plays on in the background.
 */
class StreamActivity : AppCompatActivity() {
    private val main = Handler(Looper.getMainLooper())
    private val p = StreamPlayback
    private lateinit var ui: Ui
    private lateinit var seek: Slider
    private lateinit var elapsed: TextView
    private lateinit var total: TextView
    private lateinit var title: TextView
    private lateinit var detail: TextView
    private lateinit var playPause: MaterialButton
    private lateinit var previous: MaterialButton
    private lateinit var next: MaterialButton
    private var root: FrameLayout? = null
    private var surface: SurfaceView? = null
    private var overlay: View? = null
    private var spinner: View? = null
    private var seeking = false
    private var turned = false
    private val listener: () -> Unit = { main.post { render() } }
    private val hide = Runnable { showControls(false) }
    private val tick = object : Runnable {
        override fun run() {
            showTime()
            main.postDelayed(this, TICK_MS)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (!p.active) {
            finish()
            return
        }
        ui = Ui(this)
        if (p.isVideo) buildVideo() else buildMusic()
        onBackPressedDispatcher.addCallback(this) {
            if (p.isVideo) p.stop() // a film is watched here or not at all; its place is kept on the computer
            finish()
        }
    }

    override fun onStart() {
        super.onStart()
        if (!::ui.isInitialized) return
        p.addListener(listener)
        main.post(tick)
        render()
    }

    override fun onStop() {
        p.removeListener(listener)
        main.removeCallbacks(tick)
        main.removeCallbacks(hide)
        if (p.isVideo && !isChangingConfigurations && !isFinishing) p.pause()
        super.onStop()
    }

    // -- building ----------------------------------------------------------------------------

    private fun buildVideo() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val frame = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        root = frame
        val sv = SurfaceView(this)
        sv.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) = p.attach(holder)
            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) = Unit
            override fun surfaceDestroyed(holder: SurfaceHolder) = p.detach(holder)
        })
        surface = sv
        frame.addView(sv, FrameLayout.LayoutParams(MATCH, MATCH, Gravity.CENTER))
        frame.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> fitVideo() }
        spinner = CircularProgressIndicator(this).apply { isIndeterminate = true }
        frame.addView(spinner, FrameLayout.LayoutParams(WRAP, WRAP, Gravity.CENTER))

        val back = ui.iconButton(R.drawable.ic_back, "Back") { onBackPressedDispatcher.onBackPressed() }.light()
        title = TextView(this).apply {
            setTextAppearance(com.google.android.material.R.style.TextAppearance_Material3_TitleMedium)
            setTextColor(Color.WHITE)
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
        }
        val top = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = scrim(GradientDrawable.Orientation.TOP_BOTTOM)
            addView(back)
            addView(title, LinearLayout.LayoutParams(0, WRAP, 1f))
        }
        val bottom = controls(light = true).apply {
            background = scrim(GradientDrawable.Orientation.BOTTOM_TOP)
            setPadding(ui.dp(16), ui.dp(24), ui.dp(16), ui.dp(8))
        }
        val shade = FrameLayout(this).apply {
            addView(top, FrameLayout.LayoutParams(MATCH, WRAP, Gravity.TOP))
            addView(bottom, FrameLayout.LayoutParams(MATCH, WRAP, Gravity.BOTTOM))
        }
        overlay = shade
        frame.addView(shade, FrameLayout.LayoutParams(MATCH, MATCH))
        shade.setOnClickListener { showControls(false) }
        frame.setOnClickListener { showControls(true) }
        ViewCompat.setOnApplyWindowInsetsListener(frame) { _, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            top.setPadding(bars.left + ui.dp(4), bars.top + ui.dp(4), bars.right + ui.dp(16), ui.dp(24))
            bottom.setPadding(bars.left + ui.dp(16), ui.dp(24), bars.right + ui.dp(16), bars.bottom + ui.dp(8))
            insets
        }
        setContentView(frame)
        WindowInsetsControllerCompat(window, frame).apply {
            systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            hide(WindowInsetsCompat.Type.systemBars())
        }
        detail = TextView(this) // films say where they're from in the title bar; nothing more is needed
        showControls(true)
    }

    private fun buildMusic() {
        val screen = Screen(this, "Playing on this phone", back = true) // scrolls, so landscape can't cut it off
        screen.toolbar.subtitle = "From ${p.peerName}"
        val content = screen.content
        content.gravity = Gravity.CENTER_VERTICAL
        val card = ui.card(content, padding = 16)
        val badge = ui.avatar(R.drawable.ic_music).apply {
            layoutParams = LinearLayout.LayoutParams(ui.dp(72), ui.dp(72)).apply {
                gravity = Gravity.CENTER_HORIZONTAL
                bottomMargin = ui.dp(12)
            }
        }
        card.addView(badge)
        title = ui.title("").apply { gravity = Gravity.CENTER_HORIZONTAL }
        detail = ui.text("", lines = 2).apply { gravity = Gravity.CENTER_HORIZONTAL }
        card.addView(title)
        card.addView(detail)
        card.addView(controls(light = false))
        card.addView(
            ui.bigRow(ui.button("Stop", Ui.Kind.TEXT, R.drawable.ic_close) {
                p.stop()
                finish()
            }),
        )
    }

    /** The seek bar with its times, and the buttons below. */
    private fun controls(light: Boolean): LinearLayout {
        val column = ui.column()
        seek = ui.bigSlider()
        seek.addOnSliderTouchListener(object : Slider.OnSliderTouchListener {
            override fun onStartTrackingTouch(slider: Slider) {
                seeking = true
                main.removeCallbacks(hide)
            }

            override fun onStopTrackingTouch(slider: Slider) {
                seeking = false
                p.seek(slider.value.toDouble())
                scheduleHide()
            }
        })
        seek.addOnChangeListener { _, value, fromUser -> if (fromUser) elapsed.text = clock(value.toDouble()) }
        elapsed = ui.text("", lines = 1)
        total = ui.text("", lines = 1).apply { gravity = Gravity.END }
        column.addView(seek)
        column.addView(
            LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                setPadding(ui.dp(8), 0, ui.dp(8), 0)
                addView(elapsed, LinearLayout.LayoutParams(0, WRAP, 1f))
                addView(total, LinearLayout.LayoutParams(0, WRAP, 1f))
            },
        )
        previous = ui.bigButton(ui.iconButton(R.drawable.ic_skip_previous, "Previous") { touched { p.previous() } }, SMALL_DP)
        next = ui.bigButton(ui.iconButton(R.drawable.ic_skip_next, "Next") { touched { p.next() } }, SMALL_DP)
        playPause = ui.bigButton(
            ui.iconButton(R.drawable.ic_pause, "Pause", R.attr.tetherFilledIconButton) { touched { p.toggle() } }, MAIN_DP,
        )
        val back10 = ui.bigButton(ui.iconButton(R.drawable.ic_rewind, "Back 10 seconds") { touched { p.seek(p.position - SKIP_S) } }, SIDE_DP)
        val ahead10 = ui.bigButton(ui.iconButton(R.drawable.ic_forward, "Forward 10 seconds") { touched { p.seek(p.position + SKIP_S) } }, SIDE_DP)
        column.addView(ui.bigRow(previous, back10, playPause, ahead10, next))
        if (light) {
            listOf(previous, next, back10, ahead10).forEach { it.light() }
            elapsed.setTextColor(Color.WHITE)
            total.setTextColor(Color.WHITE)
        }
        return column
    }

    private fun MaterialButton.light() = apply { iconTint = ColorStateList.valueOf(Color.WHITE) }

    private fun scrim(direction: GradientDrawable.Orientation) =
        GradientDrawable(direction, intArrayOf(Color.argb(170, 0, 0, 0), Color.TRANSPARENT))

    // -- showing ---------------------------------------------------------------------------

    private fun render() {
        if (isDestroyed) return
        if (!p.active) {
            finish()
            return
        }
        title.text = p.title.ifEmpty { "Opening…" }
        val place = if (p.count > 1) "${p.index + 1} of ${p.count}" else null
        detail.text = listOfNotNull(p.artist?.takeIf { it.isNotBlank() }, p.album?.takeIf { it.isNotBlank() }, place).joinToString(" · ")
        val paused = !p.playing && !p.loading
        playPause.setIconResource(if (paused) R.drawable.ic_play else R.drawable.ic_pause)
        playPause.contentDescription = if (paused) "Play" else "Pause"
        val several = if (p.count > 1) View.VISIBLE else View.INVISIBLE
        previous.visibility = several
        next.visibility = several
        spinner?.visibility = if (p.loading || p.buffering) View.VISIBLE else View.GONE
        if (paused) showControls(true)
        fitVideo()
        if (p.isVideo && !turned && p.videoWidth > 0) {
            turned = true
            requestedOrientation = if (p.videoWidth >= p.videoHeight) {
                ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
            } else {
                ActivityInfo.SCREEN_ORIENTATION_SENSOR_PORTRAIT
            }
        }
        showTime()
    }

    private fun showTime() {
        if (!p.active || seeking) return
        val length = p.duration
        val at = p.position
        seek.isEnabled = length > 0
        seek.valueTo = maxOf(length.toFloat(), 1f)
        seek.value = at.toFloat().coerceIn(0f, seek.valueTo)
        elapsed.text = clock(at)
        total.text = if (length > 0) clock(length) else ""
    }

    /** As big as the screen allows, the right shape. */
    private fun fitVideo() {
        val sv = surface ?: return
        val frame = root ?: return
        val w = p.videoWidth
        val h = p.videoHeight
        if (w <= 0 || h <= 0 || frame.width == 0 || frame.height == 0) return
        val scale = minOf(frame.width.toFloat() / w, frame.height.toFloat() / h)
        val lp = sv.layoutParams as FrameLayout.LayoutParams
        val width = (w * scale).toInt()
        val height = (h * scale).toInt()
        if (lp.width != width || lp.height != height) {
            lp.width = width
            lp.height = height
            sv.layoutParams = lp
        }
    }

    private fun showControls(show: Boolean) {
        val shade = overlay ?: return
        shade.visibility = if (show) View.VISIBLE else View.GONE
        main.removeCallbacks(hide)
        if (show) scheduleHide()
    }

    private fun scheduleHide() {
        if (overlay == null) return
        main.removeCallbacks(hide)
        if (p.playing) main.postDelayed(hide, HIDE_MS)
    }

    private fun touched(action: () -> Unit) {
        action()
        scheduleHide()
    }

    private companion object {
        const val MATCH = ViewGroup.LayoutParams.MATCH_PARENT
        const val WRAP = ViewGroup.LayoutParams.WRAP_CONTENT
        const val TICK_MS = 500L
        const val HIDE_MS = 4000L
        const val SKIP_S = 10.0
        const val MAIN_DP = 88
        const val SIDE_DP = 64
        const val SMALL_DP = 56

        fun clock(seconds: Double): String {
            val s = maxOf(seconds, 0.0).toLong()
            return if (s >= 3600) {
                String.format(Locale.ROOT, "%d:%02d:%02d", s / 3600, s / 60 % 60, s % 60)
            } else {
                String.format(Locale.ROOT, "%d:%02d", s / 60, s % 60)
            }
        }
    }
}
