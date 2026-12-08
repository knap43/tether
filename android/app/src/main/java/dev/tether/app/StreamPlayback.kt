package dev.tether.app

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.graphics.drawable.Icon
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaCodecList
import android.media.MediaMetadata
import android.media.MediaPlayer
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.net.wifi.WifiManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.text.TextUtils
import android.view.SurfaceHolder
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.Toast
import androidx.core.content.ContextCompat
import com.google.android.material.button.MaterialButtonToggleGroup
import dev.tether.R
import dev.tether.core.RemoteConversionBody
import dev.tether.core.RemoteError
import dev.tether.core.RemoteFileBody
import dev.tether.core.StreamItem
import dev.tether.core.StreamServer
import dev.tether.core.StreamSource
import dev.tether.core.moviesProgress
import dev.tether.core.streamClose
import dev.tether.core.streamOpen
import dev.tether.core.streamQueue
import java.io.IOException
import java.util.concurrent.CopyOnWriteArraySet
import kotlin.math.abs

/** The MIME types of every decoder this phone has, for the computer to decide what it must convert. */
object Decoders {
    val list: List<String> by lazy {
        val found = MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos
            .filter { !it.isEncoder }
            .flatMap { it.supportedTypes.asList() }
            .map { it.lowercase() }
        (found + "audio/raw").distinct() // WAV needs no decoder of its own
    }
}

/** Where what's chosen in the Music and Movies screens plays: on the computer, or here. Remembered per library. */
object PlayHere {
    private const val PREFS = "stream"

    fun get(context: Context, lib: String) =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean("here_$lib", false)

    fun set(context: Context, lib: String, here: Boolean) =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean("here_$lib", here).apply()

    /** "On the computer | On this phone", for the top of the Music and Movies screens. */
    fun chooser(ui: Ui, lib: String, computer: String): MaterialButtonToggleGroup {
        val ctx = ui.ctx
        fun option(label: String, icon: Int) = ui.button(label, Ui.Kind.OUTLINED, icon) {}.apply {
            id = View.generateViewId()
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        val there = option(computer, R.drawable.ic_computer)
        val here = option("This phone", R.drawable.ic_phone)
        return MaterialButtonToggleGroup(ctx).apply {
            isSingleSelection = true
            isSelectionRequired = true
            addView(there, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            addView(here, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            check(if (get(ctx, lib)) here.id else there.id)
            addOnButtonCheckedListener { _, id, checked -> if (checked) set(ctx, lib, id == here.id) }
        }
    }
}

/**
 * Plays a computer's music and films on this phone. Android's own player reads them from a server on
 * 127.0.0.1 that fetches them from the computer: files the phone decodes come as they are and seek
 * like any web video; the rest the computer converts as they're pulled, and a seek starts a new
 * conversion there. Everything here runs on the main thread; requests go to the node's pool.
 */
object StreamPlayback {
    const val MUSIC = "music"
    const val MOVIES = "movies"
    private const val TAG = "TetherStream"
    private const val REPORT_EVERY_S = 10.0
    private const val ROLL_ON_BELOW_S = 3600.0 // as on the computer: an episode leads on, a feature film ends the evening
    private const val RESTART_WITHIN_S = 5.0

    private val main = Handler(Looper.getMainLooper())
    private val listeners = CopyOnWriteArraySet<() -> Unit>()
    private lateinit var app: Context
    private var server: StreamServer? = null
    private var player: MediaPlayer? = null
    private var prepared = false
    private var source: StreamSource? = null
    private var url: String? = null
    private var queue: List<StreamItem> = emptyList()
    private var attempt = 0
    private var ticket = 0 // only the newest request counts
    private var opening = 0.0 // where the item being opened will start
    private var seekOnPrepare = 0.0
    private var lastReport = -REPORT_EVERY_S
    private var focus: AudioFocusRequest? = null
    private var pausedForFocus = false
    private var session: MediaSession? = null
    private var wifi: WifiManager.WifiLock? = null
    private var holder: SurfaceHolder? = null

    var peer: String? = null
        private set
    var peerName = ""
        private set
    var lib = MUSIC
        private set
    var index = 0
        private set
    var loading = false
        private set
    var buffering = false
        private set
    var videoWidth = 0
        private set
    var videoHeight = 0
        private set

    val active get() = peer != null
    val isVideo get() = lib == MOVIES
    val count get() = queue.size
    val item: StreamItem? get() = queue.getOrNull(index)

    val title: String
        get() = source?.title?.takeIf { it.isNotBlank() }
            ?: item?.path?.substringAfterLast('/')?.let { if (isVideo) it.substringBeforeLast('.') else it }
            ?: ""
    val artist: String? get() = source?.artist
    val album: String? get() = source?.album

    val playing: Boolean
        get() = try {
            prepared && player?.isPlaying == true
        } catch (e: IllegalStateException) {
            false
        }

    /** Seconds into the whole file, whether it plays as it is or converted from part way. */
    val position: Double
        get() {
            val p = player
            if (!prepared || p == null) return opening
            return (source?.start ?: 0.0) + try {
                p.currentPosition / 1000.0
            } catch (e: IllegalStateException) {
                0.0
            }
        }

    val duration: Double
        get() {
            source?.duration?.takeIf { it > 0 }?.let { return it }
            val p = player ?: return 0.0
            return if (prepared && !(source?.converted ?: true)) maxOf(p.duration, 0) / 1000.0 else 0.0
        }

    fun addListener(l: () -> Unit) = listeners.add(l)

    fun removeListener(l: () -> Unit) = listeners.remove(l)

    // -- what the screens ask for ----------------------------------------------------------

    /** Plays a track and the rest of its folder, a whole folder, or a film with its neighbours queued. */
    fun play(context: Context, peerId: String, library: String, path: String, resume: Boolean) {
        app = context.applicationContext
        val node = Hub.node ?: return
        if (active) {
            report(force = true)
            release()
        }
        focus?.let { app.getSystemService(AudioManager::class.java)?.abandonAudioFocusRequest(it) }
        focus = null // music and films ask for it differently
        peer = peerId
        peerName = node.peers.get(peerId)?.name ?: "Computer"
        lib = library
        queue = emptyList()
        index = 0
        opening = 0.0
        loading = true
        startSession()
        StreamService.start(app)
        changed()
        val t = ++ticket
        node.pool.execute {
            try {
                val q = node.streamQueue(peerId, library, path, resume)
                main.post {
                    if (t == ticket) {
                        queue = q.items
                        open(q.first, q.items[q.first].start, 0)
                    }
                }
            } catch (e: IOException) {
                // A computer whose Tether predates streaming doesn't know the request at all.
                val old = (e as? RemoteError)?.code == "unsupported"
                main.post { if (t == ticket) fail(if (old) RemoteError("outdated") else e) }
            }
        }
    }

    fun pause() {
        val p = player ?: return
        if (playing) p.pause()
        pausedForFocus = false
        report(force = true)
        changed()
    }

    fun resume() {
        val p = player ?: return
        if (prepared && !playing && takeFocus()) p.start()
        changed()
    }

    fun toggle() = if (playing) pause() else resume()

    fun seek(seconds: Double) {
        val src = source ?: return
        val end = duration
        val to = if (end > 0) seconds.coerceIn(0.0, maxOf(end - 1, 0.0)) else maxOf(seconds, 0.0)
        if (src.converted) {
            open(index, to, attempt) // a conversion only runs forwards: start another one there
        } else if (prepared) {
            player?.seekTo((to * 1000).toLong(), MediaPlayer.SEEK_CLOSEST_SYNC)
            changed()
        } else {
            seekOnPrepare = to
        }
    }

    fun next() {
        if (index + 1 < queue.size) {
            report(force = true)
            open(index + 1, queue[index + 1].start, 0)
        }
    }

    fun previous() {
        when {
            position > RESTART_WITHIN_S || index == 0 -> seek(0.0)
            else -> {
                report(force = true)
                open(index - 1, 0.0, 0)
            }
        }
    }

    fun stop() {
        if (!active) return
        report(force = true)
        ticket++
        release()
        peer = null
        queue = emptyList()
        loading = false
        focus?.let { app.getSystemService(AudioManager::class.java)?.abandonAudioFocusRequest(it) }
        focus = null
        session?.release()
        session = null
        try {
            app.unregisterReceiver(noisy)
        } catch (e: IllegalArgumentException) {
            // wasn't registered
        }
        wifi?.takeIf { it.isHeld }?.release()
        server?.close()
        server = null
        StreamService.finish()
        changed()
    }

    fun attach(h: SurfaceHolder) {
        holder = h
        try {
            player?.setDisplay(h)
        } catch (e: IllegalArgumentException) {
            // the surface is already gone
        }
    }

    fun detach(h: SurfaceHolder) {
        if (holder !== h) return
        holder = null
        try {
            player?.setDisplay(null)
        } catch (e: IllegalStateException) {
            // released meanwhile
        }
    }

    // -- the player ----------------------------------------------------------------------

    private fun open(i: Int, start: Double, tries: Int) {
        val node = Hub.node ?: return fail(RemoteError("io", "Tether isn't running"))
        val peerId = peer ?: return
        val entry = queue.getOrNull(i) ?: return stop()
        release()
        index = i
        attempt = tries
        opening = start
        loading = true
        lastReport = start
        changed()
        val t = ++ticket
        val library = lib
        node.pool.execute {
            try {
                val src = node.streamOpen(peerId, library, entry.path, Decoders.list, tries, start)
                val body = if (src.converted) {
                    RemoteConversionBody(node, peerId, src.id!!, src.mime)
                } else {
                    RemoteFileBody(node, peerId, library, entry.path, src.size, src.mime)
                }
                main.post {
                    if (t != ticket) {
                        src.id?.let { closeConversion(peerId, it) }
                    } else {
                        begin(src, server().publish(body), if (src.converted) 0.0 else start)
                    }
                }
            } catch (e: IOException) {
                main.post { if (t == ticket) fail(e) }
            }
        }
    }

    private fun server(): StreamServer {
        val node = Hub.node ?: throw IllegalStateException("no node")
        return server ?: StreamServer(node.pool) { Log.w(TAG, it) }.also { server = it }
    }

    private fun begin(src: StreamSource, address: String, seekTo: Double) {
        source = src
        url = address
        seekOnPrepare = seekTo
        val p = MediaPlayer()
        player = p
        p.setAudioAttributes(attributes())
        p.setWakeMode(app, PowerManager.PARTIAL_WAKE_LOCK)
        holder?.let { attach(it) }
        p.setOnPreparedListener { mp ->
            if (player !== mp) return@setOnPreparedListener
            prepared = true
            loading = false
            if (seekOnPrepare > 0) mp.seekTo((seekOnPrepare * 1000).toLong(), MediaPlayer.SEEK_PREVIOUS_SYNC)
            seekOnPrepare = 0.0
            if (takeFocus()) mp.start()
            changed()
        }
        p.setOnCompletionListener { mp -> if (player === mp) finished() }
        p.setOnErrorListener { mp, what, extra ->
            if (player === mp) broken(what, extra)
            true
        }
        p.setOnVideoSizeChangedListener { _, w, h ->
            videoWidth = w
            videoHeight = h
            changed()
        }
        p.setOnInfoListener { _, what, _ ->
            when (what) {
                MediaPlayer.MEDIA_INFO_BUFFERING_START -> buffering = true
                MediaPlayer.MEDIA_INFO_BUFFERING_END -> buffering = false
            }
            changed()
            false
        }
        try {
            p.setDataSource(address)
            p.prepareAsync()
        } catch (e: IOException) {
            broken(0, 0)
        } catch (e: IllegalStateException) {
            broken(0, 0)
        }
        changed()
    }

    /** It wouldn't play what came: ask for it repackaged, then converted, from where it stopped. */
    private fun broken(what: Int, extra: Int) {
        val at = if (prepared) position else opening
        Log.w(TAG, "player error $what/$extra on attempt $attempt")
        if (attempt < 2) {
            open(index, at, attempt + 1)
        } else {
            toast("This can't be played on the phone")
            if (index + 1 < queue.size && !isVideo) open(index + 1, 0.0, 0) else stop()
        }
    }

    private fun finished() {
        val length = duration
        if (isVideo) report(force = true, at = if (length > 0) length else position)
        val more = index + 1 < queue.size
        when {
            more && (!isVideo || length in 1.0..ROLL_ON_BELOW_S) -> open(index + 1, queue[index + 1].start, 0)
            else -> stop()
        }
    }

    private fun release() {
        val p = player
        player = null
        prepared = false
        buffering = false
        videoWidth = 0
        videoHeight = 0
        if (p != null) {
            p.setOnErrorListener(null)
            p.setOnCompletionListener(null)
            try {
                p.reset()
            } catch (e: IllegalStateException) {
                // released or broken; release anyway
            }
            p.release()
        }
        url?.let { server?.withdraw(it) }
        url = null
        val src = source
        source = null
        val peerId = peer
        if (src?.id != null && peerId != null) closeConversion(peerId, src.id!!)
    }

    private fun closeConversion(peerId: String, id: String) {
        val node = Hub.node ?: return
        node.pool.execute {
            try {
                node.streamClose(peerId, id)
            } catch (e: IOException) {
                // the computer drops it on its own soon
            }
        }
    }

    private fun fail(e: IOException) {
        val code = (e as? RemoteError)?.code
        toast(
            when (code) {
                "denied" -> "The computer has streaming turned off, or that's outside its folder"
                "not_found" -> "The computer can't find that"
                "unsupported" -> "There's nothing in that the phone can play"
                "outdated" -> "Update Tether on the computer to play its music and movies here"
                else -> "Couldn't reach the computer"
            },
        )
        stop()
    }

    private fun toast(text: String) = Toast.makeText(app, text, Toast.LENGTH_LONG).show()

    // -- progress, kept on the computer ----------------------------------------------------

    private val ticker = object : Runnable {
        override fun run() {
            if (!active) return
            if (playing) report()
            updateSession()
            main.postDelayed(this, 1000)
        }
    }

    private fun report(force: Boolean = false, at: Double? = null) {
        if (!isVideo) return
        val node = Hub.node ?: return
        val peerId = peer ?: return
        val path = item?.path ?: return
        val pos = at ?: position
        val length = duration
        if (pos <= 0 || (!force && abs(pos - lastReport) < REPORT_EVERY_S)) return
        lastReport = pos
        node.pool.execute {
            try {
                node.moviesProgress(peerId, path, pos, length)
            } catch (e: IOException) {
                // the next report will do
            }
        }
    }

    // -- being a good media app ------------------------------------------------------------

    private fun attributes() = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(if (isVideo) AudioAttributes.CONTENT_TYPE_MOVIE else AudioAttributes.CONTENT_TYPE_MUSIC)
        .build()

    private fun takeFocus(): Boolean {
        val am = app.getSystemService(AudioManager::class.java) ?: return true
        val request = focus ?: AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
            .setAudioAttributes(attributes())
            .setWillPauseWhenDucked(isVideo)
            .setOnAudioFocusChangeListener({ change -> onFocus(change) }, main)
            .build()
            .also { focus = it }
        return am.requestAudioFocus(request) == AudioManager.AUDIOFOCUS_REQUEST_GRANTED
    }

    private fun onFocus(change: Int) {
        when (change) {
            AudioManager.AUDIOFOCUS_LOSS -> pause()
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT, AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK -> if (playing) {
                pause()
                pausedForFocus = true
            }
            AudioManager.AUDIOFOCUS_GAIN -> if (pausedForFocus) {
                pausedForFocus = false
                resume()
            }
        }
    }

    /** Headphones pulled out: stop before the room hears it. */
    private val noisy = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (intent.action == AudioManager.ACTION_AUDIO_BECOMING_NOISY) pause()
        }
    }

    private fun startSession() {
        if (session == null) {
            session = MediaSession(app, "Tether").apply {
                setCallback(object : MediaSession.Callback() {
                    override fun onPlay() = resume()
                    override fun onPause() = pause()
                    override fun onSkipToNext() = next()
                    override fun onSkipToPrevious() = previous()
                    override fun onStop() = stop()
                    override fun onSeekTo(pos: Long) = seek(pos / 1000.0)
                }, main)
                isActive = true
            }
            ContextCompat.registerReceiver(app, noisy, IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY), ContextCompat.RECEIVER_NOT_EXPORTED)
            @Suppress("DEPRECATION") // the low-latency mode only holds while the app is in front; music plays on behind
            val lock = app.getSystemService(WifiManager::class.java)?.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, TAG)
            wifi = lock?.apply { setReferenceCounted(false); acquire() }
            main.removeCallbacks(ticker)
            main.post(ticker)
        }
    }

    val sessionToken: MediaSession.Token? get() = session?.sessionToken

    private fun updateSession() {
        val s = session ?: return
        val state = when {
            loading || buffering -> PlaybackState.STATE_BUFFERING
            playing -> PlaybackState.STATE_PLAYING
            else -> PlaybackState.STATE_PAUSED
        }
        s.setPlaybackState(
            PlaybackState.Builder()
                .setActions(
                    PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_PLAY_PAUSE or
                        PlaybackState.ACTION_SKIP_TO_NEXT or PlaybackState.ACTION_SKIP_TO_PREVIOUS or
                        PlaybackState.ACTION_STOP or PlaybackState.ACTION_SEEK_TO,
                )
                .setState(state, (position * 1000).toLong(), if (playing) 1f else 0f)
                .build(),
        )
    }

    private var shown: List<Any?> = emptyList()

    private fun changed() {
        val s = session
        if (s != null) {
            val meta = listOf(title, artist, album, duration)
            if (meta != shown) {
                shown = meta
                s.setMetadata(
                    MediaMetadata.Builder()
                        .putString(MediaMetadata.METADATA_KEY_TITLE, title)
                        .putString(MediaMetadata.METADATA_KEY_ARTIST, artist ?: peerName)
                        .putString(MediaMetadata.METADATA_KEY_ALBUM, album ?: "")
                        .putLong(MediaMetadata.METADATA_KEY_DURATION, (duration * 1000).toLong())
                        .build(),
                )
            }
            updateSession()
        }
        if (active) StreamService.refresh(app)
        listeners.forEach { it() }
    }
}

/**
 * Keeps the phone's player alive while the computer's music plays with the screen off, and shows
 * what's playing, with its controls, in the notification shade and on the lock screen.
 */
class StreamService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        super.onDestroy()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_TOGGLE -> StreamPlayback.toggle()
            ACTION_NEXT -> StreamPlayback.next()
            ACTION_PREVIOUS -> StreamPlayback.previous()
            ACTION_STOP -> StreamPlayback.stop()
        }
        // Android wants the notification up promptly after a start, even one that's about to go.
        startForeground(ID, notification(this), ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        if (!StreamPlayback.active) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
        return START_NOT_STICKY
    }

    companion object {
        private const val ID = 6
        private const val ACTION_TOGGLE = "dev.tether.stream.TOGGLE"
        private const val ACTION_NEXT = "dev.tether.stream.NEXT"
        private const val ACTION_PREVIOUS = "dev.tether.stream.PREVIOUS"
        private const val ACTION_STOP = "dev.tether.stream.STOP"
        private var instance: StreamService? = null

        fun start(context: Context) {
            context.startForegroundService(Intent(context, StreamService::class.java))
        }

        fun refresh(context: Context) {
            if (instance == null) return
            try {
                context.getSystemService(NotificationManager::class.java)?.notify(ID, notification(context))
            } catch (e: SecurityException) {
                // notifications not allowed; playback goes on regardless
            }
        }

        fun finish() {
            instance?.apply {
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }

        private fun notification(context: Context): Notification {
            fun action(label: String, icon: Int, what: String, code: Int): Notification.Action {
                val pending = PendingIntent.getService(
                    context, code, Intent(context, StreamService::class.java).setAction(what),
                    PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
                )
                return Notification.Action.Builder(Icon.createWithResource(context, icon), label, pending).build()
            }
            val p = StreamPlayback
            val open = Intent(context, StreamActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            val style = Notification.MediaStyle().setShowActionsInCompactView(0, 1, 2)
            p.sessionToken?.let { style.setMediaSession(it) }
            val detail = listOfNotNull(p.artist?.takeIf { it.isNotBlank() }, "from ${p.peerName}").joinToString(" · ")
            return Notification.Builder(context, Notifications.CH_AUDIO)
                .setSmallIcon(if (p.isVideo) R.drawable.ic_movie else R.drawable.ic_music)
                .setColor(context.md(R.color.md_primary))
                .setContentTitle(p.title.ifEmpty { "Opening…" })
                .setContentText(detail)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .setContentIntent(PendingIntent.getActivity(context, ID, open, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
                .setDeleteIntent(
                    PendingIntent.getService(
                        context, 24, Intent(context, StreamService::class.java).setAction(ACTION_STOP),
                        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
                    ),
                )
                .setStyle(style)
                .addAction(action("Previous", R.drawable.ic_skip_previous, ACTION_PREVIOUS, 22))
                .addAction(
                    if (p.playing) action("Pause", R.drawable.ic_pause, ACTION_TOGGLE, 20)
                    else action("Play", R.drawable.ic_play, ACTION_TOGGLE, 20),
                )
                .addAction(action("Next", R.drawable.ic_skip_next, ACTION_NEXT, 23))
                .addAction(action("Stop", R.drawable.ic_close, ACTION_STOP, 21))
                .build()
        }
    }
}
