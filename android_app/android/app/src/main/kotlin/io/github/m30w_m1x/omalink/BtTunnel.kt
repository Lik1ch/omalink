package io.github.m30w_m1x.omalink

import android.annotation.SuppressLint
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.util.Log
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.IOException
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import kotlin.concurrent.thread

/**
 * Bluetooth fallback transport for the OmaLink bridge.
 *
 * Opens one RFCOMM link to the PC (extras/bt-tunnel/omalink_bt_tunnel.py) and
 * exposes it as a local TCP port on 127.0.0.1. Every TCP connection the app
 * makes to that port becomes a multiplexed stream on the link, so the Dart
 * side keeps using plain HTTPS/WSS with its pinned certificate — this class
 * only moves opaque bytes.
 *
 * Frame: u8 type (1 OPEN, 2 DATA, 3 CLOSE) | u32 stream id | u32 length | payload
 */
object BtTunnel {
    private const val TAG = "OmaLinkBtTunnel"
    const val SERVICE_UUID = "8c3f0a8e-6d2b-4b1e-9f4a-0b7e5c2d1a01" // matches omalink_bt_tunnel.py
    private const val RFCOMM_CHANNEL = 22 // fixed channel registered by the PC (fallback if SDP lookup fails)
    private const val T_OPEN = 1
    private const val T_DATA = 2
    private const val T_CLOSE = 3
    private const val CHUNK = 16 * 1024
    private const val MAX_FRAME = 1024 * 1024

    @Volatile private var link: Link? = null

    /** Connects (or reuses a live link) and returns the local port to talk to. Blocking. */
    @Synchronized
    fun start(context: Context, address: String): Int {
        link?.let { current ->
            if (current.alive && current.address.equals(address, ignoreCase = true)) return current.localPort
            current.close()
        }
        val fresh = Link(context.applicationContext, address)
        fresh.open()
        link = fresh
        return fresh.localPort
    }

    @Synchronized
    fun stop() {
        link?.close()
        link = null
    }

    fun status(): Map<String, Any?> {
        val l = link
        return mapOf(
            "running" to (l?.alive == true),
            "address" to l?.address,
            "port" to (l?.localPort ?: 0),
        )
    }

    @SuppressLint("MissingPermission")
    fun bondedDevices(context: Context): List<Map<String, String>> {
        val adapter = context.getSystemService(BluetoothManager::class.java)?.adapter ?: return emptyList()
        if (!adapter.isEnabled) return emptyList()
        return adapter.bondedDevices.orEmpty()
            .map { mapOf("name" to (it.name ?: it.address), "address" to it.address) }
            .sortedBy { it["name"] }
    }

    private class Link(private val context: Context, val address: String) {
        @Volatile var alive = false
        var localPort = 0
        private lateinit var bt: BluetoothSocket
        private lateinit var server: ServerSocket
        private lateinit var out: DataOutputStream
        private val writeLock = Any()
        private val streams = ConcurrentHashMap<Int, Socket>()
        private val nextId = AtomicInteger(1)

        @SuppressLint("MissingPermission")
        fun open() {
            val adapter = context.getSystemService(BluetoothManager::class.java)?.adapter
                ?: throw IOException("No Bluetooth adapter")
            if (!adapter.isEnabled) throw IOException("Bluetooth is off")
            val device = adapter.getRemoteDevice(address)
            runCatching { adapter.cancelDiscovery() }
            // 1) normal: SDP lookup of our service UUID
            var socket = device.createRfcommSocketToServiceRecord(UUID.fromString(SERVICE_UUID))
            try {
                socket.connect()
            } catch (first: IOException) {
                runCatching { socket.close() }
                Log.w(TAG, "UUID connect failed (${first.message}), trying channel $RFCOMM_CHANNEL")
                // 2) fallback: connect straight to the fixed RFCOMM channel (stale SDP cache etc.)
                socket = try {
                    @Suppress("DiscouragedPrivateApi")
                    val m = device.javaClass.getMethod("createRfcommSocket", Int::class.javaPrimitiveType)
                    (m.invoke(device, RFCOMM_CHANNEL) as BluetoothSocket).also { it.connect() }
                } catch (second: Exception) {
                    val why2 = (second.cause ?: second).message ?: second.javaClass.simpleName
                    throw IOException("RFCOMM to $address failed. UUID: ${first.message}; channel $RFCOMM_CHANNEL: $why2", first)
                }
            }
            bt = socket
            out = DataOutputStream(BufferedOutputStream(bt.outputStream, 32 * 1024))
            server = ServerSocket(0, 50, InetAddress.getByName("127.0.0.1"))
            localPort = server.localPort
            alive = true
            Log.i(TAG, "link up to $address, local port $localPort")
            thread(isDaemon = true, name = "omalink-bt-reader") { readLoop() }
            thread(isDaemon = true, name = "omalink-bt-accept") { acceptLoop() }
        }

        private fun send(type: Int, id: Int, buf: ByteArray? = null, len: Int = 0) {
            synchronized(writeLock) {
                out.writeByte(type)
                out.writeInt(id)
                out.writeInt(len)
                if (len > 0 && buf != null) out.write(buf, 0, len)
                out.flush()
            }
        }

        private fun acceptLoop() {
            try {
                while (alive) {
                    val s = server.accept()
                    s.tcpNoDelay = true
                    val id = nextId.getAndIncrement()
                    streams[id] = s
                    send(T_OPEN, id)
                    thread(isDaemon = true, name = "omalink-bt-stream-$id") { pump(id, s) }
                }
            } catch (_: IOException) {
            } finally {
                close()
            }
        }

        /** App -> PC. */
        private fun pump(id: Int, s: Socket) {
            val buf = ByteArray(CHUNK)
            try {
                val input = s.getInputStream()
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    send(T_DATA, id, buf, n)
                }
            } catch (_: IOException) {
            } finally {
                if (streams.remove(id) != null) runCatching { send(T_CLOSE, id) }
                runCatching { s.close() }
            }
        }

        /** PC -> app. */
        private fun readLoop() {
            try {
                val input = DataInputStream(BufferedInputStream(bt.inputStream, 32 * 1024))
                while (alive) {
                    val type = input.readUnsignedByte()
                    val id = input.readInt()
                    val len = input.readInt()
                    if (len < 0 || len > MAX_FRAME) throw IOException("bad frame length $len")
                    val payload = ByteArray(len)
                    input.readFully(payload)
                    when (type) {
                        T_DATA -> streams[id]?.let { s ->
                            try {
                                s.getOutputStream().write(payload)
                            } catch (_: IOException) {
                                closeStream(id, notify = true)
                            }
                        }
                        T_CLOSE -> closeStream(id, notify = false)
                    }
                }
            } catch (e: IOException) {
                Log.i(TAG, "link to $address closed: ${e.message}")
            } finally {
                close()
            }
        }

        private fun closeStream(id: Int, notify: Boolean) {
            streams.remove(id)?.let { runCatching { it.close() } }
            if (notify) runCatching { send(T_CLOSE, id) }
        }

        fun close() {
            if (!alive) return
            alive = false
            runCatching { server.close() }
            runCatching { bt.close() }
            streams.values.forEach { runCatching { it.close() } }
            streams.clear()
        }
    }
}
