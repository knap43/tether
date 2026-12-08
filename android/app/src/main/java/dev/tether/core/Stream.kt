package dev.tether.core

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.security.SecureRandom
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/** The most asked of the computer at once: 32 chunks, so a stream never backs up the connection. */
const val STREAM_WINDOW = 2 * 1024 * 1024
private const val PULL_TIMEOUT_MS = 120_000L // a conversion of a big film can take a while to start

/** One entry of a queue to play: its path in the library, and the second to open it at. */
data class StreamItem(val path: String, val start: Double)

data class StreamQueue(val items: List<StreamItem>, val first: Int)

/** How the computer offers a file: as it is, [size] bytes read in ranges, or converted as it's pulled ([id]). */
data class StreamSource(
    val converted: Boolean,
    val size: Long,
    val mime: String,
    val id: String?,
    /** Seconds; 0 if the computer couldn't tell. */
    val duration: Double,
    /** Where a conversion begins, in seconds; the player's own clock starts again at 0 there. */
    val start: Double,
    val title: String?,
    val artist: String?,
    val album: String?,
)

private fun Node.channelTo(peerId: String): Channel = session(peerId)?.channel ?: throw RemoteError("not_found", "not connected")

private fun JsonObject.number(k: String) = (this[k] as? JsonPrimitive)?.takeIf { !it.isString }?.doubleOrNull

/** What to play for a track (its folder), a folder (everything in it) or a film (its folder, each where it was left). */
fun Node.streamQueue(peerId: String, lib: String, path: String, resume: Boolean): StreamQueue {
    val m = channelTo(peerId).request(jobj("t" to "stream_queue", "lib" to lib, "path" to path, "resume" to resume)).msg
    val items = m.arr("items").orEmpty().mapNotNull { it.asObj() }.map { StreamItem(it.str("path").orEmpty(), it.number("start") ?: 0.0) }
    val first = m.int("first") ?: 0
    if (items.isEmpty() || first !in items.indices) throw RemoteError("io", "nothing to play")
    return StreamQueue(items, first)
}

/**
 * Asks how a file will come. [decodes] lists the MIME types this phone decodes; [attempt] goes up each
 * time what was sent wouldn't play (1: repackage, 2: convert everything); [start] is where a conversion begins.
 */
fun Node.streamOpen(peerId: String, lib: String, path: String, decodes: List<String>, attempt: Int, start: Double): StreamSource {
    val m = channelTo(peerId).request(
        jobj("t" to "stream_open", "lib" to lib, "path" to path, "decodes" to decodes, "attempt" to attempt, "start" to start),
    ).msg
    val converted = m.str("mode") == "transcode"
    return StreamSource(
        converted = converted,
        size = m.long("size") ?: -1L,
        mime = m.str("mime") ?: "application/octet-stream",
        id = m.str("id"),
        duration = m.number("duration") ?: 0.0,
        start = if (converted) m.number("start") ?: start else 0.0,
        title = m.str("title"),
        artist = m.str("artist"),
        album = m.str("album"),
    ).also { if (it.converted && it.id == null) throw RemoteError("io", "no stream id") }
}

/** Lets go of a conversion; harmless if it's already gone. */
fun Node.streamClose(peerId: String, id: String) {
    session(peerId)?.channel?.request(jobj("t" to "stream_close", "id" to id))
}

/** Tells the computer how far a film got here, so every device picks it up from there. */
fun Node.moviesProgress(peerId: String, path: String, position: Double, length: Double) {
    channelTo(peerId).request(jobj("t" to "movies_progress", "path" to path, "position" to position, "length" to length))
}

/** Something the local server can hand the player. */
interface StreamBody {
    /** Bytes in all, or -1 for an endless stream with no ranges. */
    val size: Long
    val mime: String

    /** Writes [offset, offset+length) to [out], or for an endless stream everything from the beginning. */
    fun copy(offset: Long, length: Long, out: OutputStream)
}

/** A file the phone can play as it is: each range is read from the computer a window at a time. */
class RemoteFileBody(
    private val node: Node,
    private val peerId: String,
    private val lib: String,
    private val path: String,
    override val size: Long,
    override val mime: String,
) : StreamBody {
    override fun copy(offset: Long, length: Long, out: OutputStream) {
        var at = offset
        val end = offset + length
        while (at < end) {
            val res = node.channelTo(peerId).request(
                jobj("t" to "stream_read", "lib" to lib, "path" to path, "offset" to at, "length" to minOf(STREAM_WINDOW.toLong(), end - at)),
            )
            val inc = res.incoming ?: throw IOException("no stream")
            val got = try {
                inc.copyTo(out)
            } finally {
                if (!inc.done) inc.abort()
            }
            if (got == 0L) return // the file shrank
            at += got
        }
    }
}

/**
 * A conversion, pulled a window at a time as the player reads, so a paused player holds it still. It can
 * only go forwards, but players open a stream twice to have a look first, so the beginning is kept and
 * replayed to whoever asks again; a newer reader takes over from an older one.
 */
class RemoteConversionBody(
    private val node: Node,
    private val peerId: String,
    private val id: String,
    override val mime: String,
) : StreamBody {
    override val size = -1L
    private val lock = ReentrantLock()
    private val head = ByteArrayOutputStream()
    private var pulled = 0L
    private val generation = AtomicInteger()

    override fun copy(offset: Long, length: Long, out: OutputStream) {
        val mine = generation.incrementAndGet()
        lock.withLock {
            if (mine != generation.get()) return
            if (head.size().toLong() == pulled) head.writeTo(out) // all there was so far, from the start
            while (mine == generation.get()) {
                val res = node.channelTo(peerId).request(
                    jobj("t" to "stream_pull", "id" to id, "length" to STREAM_WINDOW),
                    timeoutMs = PULL_TIMEOUT_MS,
                )
                val inc = res.incoming ?: throw IOException("no stream")
                var got = 0L
                try {
                    while (true) {
                        val b = inc.read()
                        if (b.isEmpty()) break
                        if (head.size().toLong() == pulled + got && pulled + got < HEAD_KEEP) head.write(b)
                        got += b.size
                        out.write(b)
                    }
                } finally {
                    if (!inc.done) inc.abort()
                    pulled += got
                }
                if (got == 0L) return // the end of the film
                out.flush()
            }
        }
    }

    private companion object {
        const val HEAD_KEEP = 4L * 1024 * 1024
    }
}

/**
 * Hands the computer's files to this phone's player over HTTP on 127.0.0.1, where they look like any
 * web stream: a file it plays as it is answers ranges, so seeking is the player's own; a conversion is
 * one long response. The address holds a secret, since other apps on the phone may connect to it too.
 */
class StreamServer(private val pool: ExecutorService, private val log: (String) -> Unit) {
    private val token = ByteArray(16).also { SecureRandom().nextBytes(it) }.joinToString("") { "%02x".format(it) }
    private val bodies = ConcurrentHashMap<String, StreamBody>()
    private val next = AtomicInteger()

    @Volatile
    private var server: ServerSocket? = null

    /** An address the player can open for [body], until [withdraw]. */
    @Synchronized
    fun publish(body: StreamBody): String {
        val s = server ?: ServerSocket(0, 8, InetAddress.getByName("127.0.0.1")).also {
            server = it
            Thread({ accept(it) }, "tether-stream-server").apply { isDaemon = true }.start()
        }
        val id = next.incrementAndGet().toString()
        bodies[id] = body
        return "http://127.0.0.1:${s.localPort}/$token/$id"
    }

    fun withdraw(url: String) {
        bodies.remove(url.substringAfterLast('/'))
    }

    @Synchronized
    fun close() {
        bodies.clear()
        try {
            server?.close()
        } catch (e: IOException) {
            // closing anyway
        }
        server = null
    }

    private fun accept(s: ServerSocket) {
        while (!s.isClosed) {
            val c = try {
                s.accept()
            } catch (e: IOException) {
                return
            }
            pool.execute { serve(c) }
        }
    }

    private fun serve(c: Socket) {
        c.use {
            try {
                c.soTimeout = 30_000
                val input = BufferedInputStream(c.getInputStream())
                val request = readLine(input) ?: return
                val headers = mutableMapOf<String, String>()
                while (true) {
                    val line = readLine(input) ?: return
                    if (line.isEmpty()) break
                    val colon = line.indexOf(':')
                    if (colon > 0) headers[line.substring(0, colon).trim().lowercase()] = line.substring(colon + 1).trim()
                }
                c.soTimeout = 0 // a paused player may leave a response half-read for as long as it likes
                val parts = request.split(' ')
                val out = c.getOutputStream().buffered(64 * 1024)
                if (parts.size < 2 || parts[0] !in setOf("GET", "HEAD")) return respond(out, "405 Method Not Allowed")
                val segments = parts[1].trimStart('/').split('/')
                val body = if (segments.size == 2 && segments[0] == token) bodies[segments[1]] else null
                if (body == null) return respond(out, "404 Not Found")
                send(out, body, headers["range"], parts[0] == "HEAD")
            } catch (e: IOException) {
                // the player hung up, usually to seek
            } catch (e: RuntimeException) {
                log("stream server: $e")
            }
        }
    }

    private fun send(out: OutputStream, body: StreamBody, range: String?, headOnly: Boolean) {
        val size = body.size
        if (size < 0) {
            out.write("HTTP/1.1 200 OK\r\nContent-Type: ${body.mime}\r\nConnection: close\r\n\r\n".toByteArray())
            if (!headOnly) body.copy(0, -1, out)
            out.flush()
            return
        }
        var start = 0L
        var end = size // exclusive
        var partial = false
        val m = range?.let { Regex("""bytes=(\d*)-(\d*)""").matchEntire(it.trim()) }
        if (m != null) {
            val (a, b) = m.destructured
            when {
                a.isEmpty() && b.isNotEmpty() -> start = maxOf(0L, size - b.toLong())
                a.isNotEmpty() -> {
                    start = a.toLong()
                    if (b.isNotEmpty()) end = minOf(size, b.toLong() + 1)
                }
            }
            partial = true
            if (start >= size || end <= start) {
                return respond(out, "416 Range Not Satisfiable", "Content-Range: bytes */$size\r\n")
            }
        }
        val head = StringBuilder()
            .append(if (partial) "HTTP/1.1 206 Partial Content\r\n" else "HTTP/1.1 200 OK\r\n")
            .append("Content-Type: ${body.mime}\r\nAccept-Ranges: bytes\r\nContent-Length: ${end - start}\r\nConnection: close\r\n")
        if (partial) head.append("Content-Range: bytes $start-${end - 1}/$size\r\n")
        out.write(head.append("\r\n").toString().toByteArray())
        if (!headOnly) body.copy(start, end - start, out)
        out.flush()
    }

    private fun respond(out: OutputStream, status: String, extra: String = "") {
        out.write("HTTP/1.1 $status\r\n${extra}Content-Length: 0\r\nConnection: close\r\n\r\n".toByteArray())
        out.flush()
    }

    private fun readLine(input: InputStream): String? {
        val sb = StringBuilder()
        while (sb.length < 8192) {
            val b = input.read()
            if (b < 0) return if (sb.isEmpty()) null else sb.toString()
            if (b == '\n'.code) return sb.toString().trimEnd('\r')
            sb.append(b.toChar())
        }
        throw IOException("header line too long")
    }
}
