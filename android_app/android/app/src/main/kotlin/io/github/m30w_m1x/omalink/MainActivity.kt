package io.github.m30w_m1x.omalink

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ComponentName
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.media.RingtoneManager
import android.net.Uri
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.net.wifi.WifiManager
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.provider.Settings
import android.util.Base64
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodChannel
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.Executors

class MainActivity : FlutterActivity() {
    companion object {
        private const val METHOD_CHANNEL = "io.github.m30w_m1x.omalink/continuity"
        private const val EVENT_CHANNEL = "io.github.m30w_m1x.omalink/continuity_events"
        private const val MAX_SHARE_BYTES = 25 * 1024 * 1024
        private const val ACTION_STOP_RINGING = "io.github.m30w_m1x.omalink.STOP_RINGING"
        private const val FIND_MY_PHONE_CHANNEL = "omalink_find_my_phone"
        private const val FIND_MY_PHONE_NOTIF_ID = 4249
        private val LAUNCHER_ALIASES = linkedMapOf(
            "classic" to "io.github.m30w_m1x.omalink.LauncherDefault",
            "anime_girl" to "io.github.m30w_m1x.omalink.LauncherAnimeGirl",
            "arcane_cat" to "io.github.m30w_m1x.omalink.LauncherArcaneCat",
            "cyber_mage" to "io.github.m30w_m1x.omalink.LauncherCyberMage",
            "astral_spirit" to "io.github.m30w_m1x.omalink.LauncherAstralSpirit",
        )
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val ioExecutor = Executors.newSingleThreadExecutor()
    private var multicastLock: WifiManager.MulticastLock? = null
    private var eventSink: EventChannel.EventSink? = null
    private var pendingShare: Map<String, Any>? = null
    private var pendingPairUri: String? = null
    private var mediaPlayer: MediaPlayer? = null
    private var stopRingRunnable: Runnable? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        handleIncomingIntent(intent, emitLive = false)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIncomingIntent(intent, emitLive = true)
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)

        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, METHOD_CHANNEL)
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "isNotificationListenerEnabled" -> {
                        result.success(isNotificationServiceEnabled())
                    }
                    "openNotificationListenerSettings" -> {
                        val intent = Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS).apply {
                            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        startActivity(intent)
                        result.success(true)
                    }
                    "consumePendingShare" -> {
                        val payload = pendingShare
                        pendingShare = null
                        result.success(payload)
                    }
                    "consumePendingPairUri" -> {
                        val uri = pendingPairUri
                        pendingPairUri = null
                        result.success(uri)
                    }
                    "replyToNotification" -> {
                        val replyId = call.argument<String>("replyId") ?: ""
                        val text = call.argument<String>("text") ?: ""
                        val ok = WizardNotificationListenerService.sendInlineReply(
                            applicationContext,
                            replyId,
                            text,
                        )
                        result.success(ok)
                    }
                    "getDeviceStatus" -> {
                        result.success(readBatteryStatus())
                    }
                    "ringPhone" -> {
                        val duration = call.argument<Int>("duration") ?: 12
                        startRinging(duration)
                        result.success(true)
                    }
                    "stopRinging" -> {
                        stopRinging()
                        result.success(true)
                    }
                    "discoverBridges" -> {
                        discoverMdnsBridges { found ->
                            mainHandler.post { result.success(found) }
                        }
                    }
                    "saveToDownloads" -> {
                        val filename = call.argument<String>("filename") ?: "download.bin"
                        val bytes = call.argument<ByteArray>("bytes")
                        if (bytes == null) {
                            result.success(null)
                        } else {
                            ioExecutor.execute {
                                val savedPath = saveBytesToDownloads(filename, bytes)
                                mainHandler.post { result.success(savedPath) }
                            }
                        }
                    }
                    "setLauncherIcon" -> {
                        val iconId = call.argument<String>("iconId") ?: "classic"
                        result.success(applyLauncherIcon(iconId))
                    }
                    "getLauncherIcon" -> {
                        result.success(currentLauncherIcon())
                    }
                    "startBackgroundService" -> {
                        val subtitle = call.argument<String>("subtitle")
                        try {
                            OmaLinkBackgroundService.start(applicationContext, subtitle)
                            result.success(true)
                        } catch (_: Exception) {
                            result.success(false)
                        }
                    }
                    "stopBackgroundService" -> {
                        OmaLinkBackgroundService.stop(applicationContext)
                        result.success(true)
                    }
                    "isIgnoringBatteryOptimizations" -> {
                        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager
                        val ignoring = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && pm != null) {
                            pm.isIgnoringBatteryOptimizations(packageName)
                        } else {
                            true
                        }
                        result.success(ignoring)
                    }
                    "openBatteryOptimizationSettings" -> {
                        try {
                            val intent = Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS).apply {
                                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            }
                            startActivity(intent)
                            result.success(true)
                        } catch (_: Exception) {
                            result.success(false)
                        }
                    }
                    "startTailscale" -> {
                        // Tailscale's own automation entry points (see its AndroidManifest):
                        // AutomationActivity reliably wakes a stopped app; IPNReceiver as fallback.
                        val ok = try {
                            startActivity(
                                Intent("com.tailscale.ipn.CONNECT_VPN")
                                    .setClassName("com.tailscale.ipn", "com.tailscale.ipn.AutomationActivity")
                                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            )
                            true
                        } catch (_: Exception) {
                            try {
                                sendBroadcast(
                                    Intent("com.tailscale.ipn.CONNECT_VPN")
                                        .setClassName("com.tailscale.ipn", "com.tailscale.ipn.IPNReceiver")
                                )
                                true
                            } catch (_: Exception) {
                                false
                            }
                        }
                        result.success(ok)
                    }
                    "acquireMulticastLock" -> {
                        if (multicastLock == null) {
                            multicastLock = applicationContext.getSystemService(WifiManager::class.java)
                                ?.createMulticastLock("omalink-p2p-beacon")
                                ?.apply { setReferenceCounted(false); acquire() }
                        }
                        result.success(true)
                    }
                    "btHasPermission" -> {
                        result.success(hasBluetoothConnectPermission())
                    }
                    "btRequestPermission" -> {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && !hasBluetoothConnectPermission()) {
                            requestPermissions(arrayOf(android.Manifest.permission.BLUETOOTH_CONNECT), 7342)
                        }
                        result.success(true)
                    }
                    "btBondedDevices" -> {
                        val devices = try {
                            BtTunnel.bondedDevices(applicationContext)
                        } catch (_: SecurityException) {
                            emptyList()
                        }
                        result.success(devices)
                    }
                    "btTunnelStart" -> {
                        val address = call.argument<String>("address") ?: ""
                        ioExecutor.execute {
                            val reply: Map<String, Any?> = try {
                                if (!hasBluetoothConnectPermission()) throw SecurityException("Bluetooth permission not granted")
                                mapOf("port" to BtTunnel.start(applicationContext, address))
                            } catch (e: Exception) {
                                mapOf("error" to (e.message ?: e.javaClass.simpleName))
                            }
                            mainHandler.post { result.success(reply) }
                        }
                    }
                    "btTunnelStop" -> {
                        ioExecutor.execute { BtTunnel.stop() }
                        result.success(true)
                    }
                    "btTunnelStatus" -> {
                        result.success(BtTunnel.status())
                    }
                    else -> result.notImplemented()
                }
            }

        EventChannel(flutterEngine.dartExecutor.binaryMessenger, EVENT_CHANNEL)
            .setStreamHandler(
                object : EventChannel.StreamHandler {
                    override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                        eventSink = events
                        WizardNotificationListenerService.onNotificationRelayed = { payload ->
                            mainHandler.post {
                                eventSink?.success(payload)
                            }
                        }
                    }

                    override fun onCancel(arguments: Any?) {
                        eventSink = null
                        WizardNotificationListenerService.onNotificationRelayed = null
                    }
                },
            )
    }

    private fun isNotificationServiceEnabled(): Boolean {
        val cn = ComponentName(this, WizardNotificationListenerService::class.java)
        val flat = Settings.Secure.getString(contentResolver, "enabled_notification_listeners")
            ?: return false
        return flat.split(':').any { entry ->
            entry == cn.flattenToString() || entry == cn.flattenToShortString()
        }
    }

    private fun resolveDeviceName(): String {
        val candidates = listOfNotNull(
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N_MR1) {
                runCatching { Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME) }.getOrNull()
            } else null,
            runCatching { Settings.Secure.getString(contentResolver, "bluetooth_name") }.getOrNull(),
            runCatching { Settings.System.getString(contentResolver, "device_name") }.getOrNull(),
        )
        for (raw in candidates) {
            val clean = raw.trim()
            if (clean.isNotEmpty() && !clean.equals("android", ignoreCase = true)) {
                return clean
            }
        }
        val manufacturer = (Build.MANUFACTURER ?: "").trim()
        val model = (Build.MODEL ?: "").trim()
        if (model.isEmpty()) return "Phone"
        return if (manufacturer.isNotEmpty() && !model.startsWith(manufacturer, ignoreCase = true)) {
            "${manufacturer.replaceFirstChar { it.uppercase() }} $model"
        } else {
            model
        }
    }

    private fun readBatteryStatus(): Map<String, Any> {
        val intent = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val pct = if (level >= 0 && scale > 0) (level * 100) / scale else -1
        val status = intent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val plugged = intent?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0
        // Only true when the phone is actively charging (never when unplugged or merely full)
        val charging = status == BatteryManager.BATTERY_STATUS_CHARGING && plugged != 0
        return mapOf(
            "name" to resolveDeviceName(),
            "battery" to pct,
            "charging" to charging,
        )
    }

    private fun showFindMyPhoneNotification() {
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                val chan = NotificationChannel(
                    FIND_MY_PHONE_CHANNEL,
                    "Find My Phone Alerts",
                    NotificationManager.IMPORTANCE_HIGH,
                ).apply {
                    description = "High-priority alert allowing you to stop Find My Phone ringing"
                    lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                }
                nm.createNotificationChannel(chan)
            }
            val stopIntent = Intent(this, MainActivity::class.java).apply {
                action = ACTION_STOP_RINGING
                putExtra("stop_ringing", true)
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            }
            val pendingFlags = PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
            val stopPending = PendingIntent.getActivity(this, 4249, stopIntent, pendingFlags)

            val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                Notification.Builder(this, FIND_MY_PHONE_CHANNEL)
            } else {
                @Suppress("DEPRECATION")
                Notification.Builder(this)
            }
            @Suppress("DEPRECATION")
            val stopAction = Notification.Action.Builder(
                android.R.drawable.ic_lock_silent_mode,
                "Stop Ringing",
                stopPending,
            ).build()

            builder
                .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
                .setContentTitle("Find My Phone Alert")
                .setContentText("Playing sound from your Omarchy desktop. Tap to stop ringing.")
                .setCategory(Notification.CATEGORY_ALARM)
                .setContentIntent(stopPending)
                .setDeleteIntent(stopPending)
                .setAutoCancel(true)
                .addAction(stopAction)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
                builder.setVisibility(Notification.VISIBILITY_PUBLIC)
            }
            nm.notify(FIND_MY_PHONE_NOTIF_ID, builder.build())
        } catch (_: Exception) {}
    }

    private fun cancelFindMyPhoneNotification() {
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            nm?.cancel(FIND_MY_PHONE_NOTIF_ID)
        } catch (_: Exception) {}
    }

    private fun startRinging(durationSec: Int) {
        stopRinging(notifyFlutter = false)
        try {
            val uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)
                ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE)
            val player = MediaPlayer().apply {
                setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_ALARM)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build(),
                )
                setDataSource(applicationContext, uri)
                isLooping = true
                prepare()
                start()
            }
            mediaPlayer = player
            showFindMyPhoneNotification()
            val r = Runnable { stopRinging(notifyFlutter = true) }
            stopRingRunnable = r
            mainHandler.postDelayed(r, durationSec.coerceIn(3, 30) * 1000L)
        } catch (_: Exception) {
            stopRinging(notifyFlutter = true)
        }
    }

    private fun stopRinging(notifyFlutter: Boolean = true) {
        stopRingRunnable?.let { mainHandler.removeCallbacks(it) }
        stopRingRunnable = null
        try {
            mediaPlayer?.stop()
            mediaPlayer?.release()
        } catch (_: Exception) {}
        mediaPlayer = null
        cancelFindMyPhoneNotification()
        if (notifyFlutter) {
            mainHandler.post {
                eventSink?.success(mapOf("event" to "ring_stopped"))
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun discoverMdnsBridges(onComplete: (List<Map<String, Any>>) -> Unit) {
        val nsd = getSystemService(Context.NSD_SERVICE) as? NsdManager
        if (nsd == null) {
            onComplete(emptyList())
            return
        }
        val discovered = mutableListOf<Map<String, Any>>()
        val seen = mutableSetOf<String>()
        val listener = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(regType: String) {}
            override fun onServiceFound(service: NsdServiceInfo) {
                nsd.resolveService(
                    service,
                    object : NsdManager.ResolveListener {
                        override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {}
                        override fun onServiceResolved(serviceInfo: NsdServiceInfo) {
                            val hostAddr = serviceInfo.host?.hostAddress ?: return
                            val port = serviceInfo.port
                            val key = "$hostAddr:$port"
                            synchronized(discovered) {
                                if (seen.add(key)) {
                                    val attrs = serviceInfo.attributes
                                    val tls = attrs["tls"]?.let { String(it) } == "1"
                                    val fp = attrs["fp"]?.let { String(it) } ?: ""
                                    val ts = attrs["ts"]?.let { String(it) } ?: ""
                                    discovered.add(
                                        mapOf(
                                            "name" to serviceInfo.serviceName,
                                            "host" to hostAddr,
                                            "port" to port,
                                            "tls" to tls,
                                            "fp" to fp,
                                            "ts" to ts,
                                        ),
                                    )
                                }
                            }
                        }
                    },
                )
            }
            override fun onServiceLost(service: NsdServiceInfo) {}
            override fun onDiscoveryStopped(serviceType: String) {}
            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {}
            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        }

        try {
            nsd.discoverServices("_omalink._tcp.", NsdManager.PROTOCOL_DNS_SD, listener)
            mainHandler.postDelayed({
                try {
                    nsd.stopServiceDiscovery(listener)
                } catch (_: Exception) {}
                val snapshot = synchronized(discovered) { discovered.toList() }
                onComplete(snapshot)
            }, 2200L)
        } catch (_: Exception) {
            onComplete(emptyList())
        }
    }

    private fun saveBytesToDownloads(filename: String, bytes: ByteArray): String? {
        return try {
            val safeName = filename.replace(Regex("[^A-Za-z0-9._ -]"), "_").ifBlank { "omarchy_file" }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                    put(MediaStore.Downloads.MIME_TYPE, "application/octet-stream")
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: return null
                contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
                "Downloads/$safeName"
            } else {
                @Suppress("DEPRECATION")
                val dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
                dir.mkdirs()
                val file = File(dir, safeName)
                FileOutputStream(file).use { it.write(bytes) }
                file.absolutePath
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun queryDisplayName(uri: Uri): String {
        try {
            contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                if (c.moveToFirst()) {
                    val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (idx >= 0) {
                        val name = c.getString(idx)
                        if (!name.isNullOrBlank()) return name
                    }
                }
            }
        } catch (_: Exception) {}
        return uri.lastPathSegment?.substringAfterLast('/') ?: "shared_file"
    }

    private fun handleIncomingIntent(intent: Intent?, emitLive: Boolean) {
        if (intent == null) return

        if (intent.action == ACTION_STOP_RINGING || intent.getBooleanExtra("stop_ringing", false)) {
            stopRinging(notifyFlutter = true)
            return
        }

        // 1. Pairing QR Deep Link: omalink://pair?host=...&port=...&token=...
        if (intent.action == Intent.ACTION_VIEW) {
            val data = intent.data
            if (data != null && (data.scheme == "omalink" || data.scheme == "omarchy-wizard")) {
                val uriStr = data.toString()
                if (emitLive && eventSink != null) {
                    mainHandler.post {
                        eventSink?.success(mapOf("event" to "pair_uri", "uri" to uriStr))
                    }
                } else {
                    pendingPairUri = uriStr
                }
                return
            }
        }

        if (intent.action != Intent.ACTION_SEND) return
        val mime = intent.type ?: ""
        val callerPkg = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP_MR1) {
            referrer?.host ?: ""
        } else {
            ""
        }

        // 2. Shared File / Photo (ACTION_SEND with EXTRA_STREAM)
        @Suppress("DEPRECATION")
        val streamUri = intent.getParcelableExtra<Uri>(Intent.EXTRA_STREAM)
        if (streamUri != null) {
            ioExecutor.execute {
                try {
                    val fname = queryDisplayName(streamUri)
                    val baos = ByteArrayOutputStream()
                    contentResolver.openInputStream(streamUri)?.use { input ->
                        val buf = ByteArray(16384)
                        var total = 0
                        while (true) {
                            val read = input.read(buf)
                            if (read <= 0) break
                            total += read
                            if (total > MAX_SHARE_BYTES) return@execute
                            baos.write(buf, 0, read)
                        }
                    }
                    val b64 = Base64.encodeToString(baos.toByteArray(), Base64.NO_WRAP)
                    val payload = mapOf(
                        "event" to "share_file",
                        "filename" to fname,
                        "dataBase64" to b64,
                        "mimeType" to mime,
                        "packageName" to callerPkg,
                    )
                    if (emitLive && eventSink != null) {
                        mainHandler.post { eventSink?.success(payload) }
                    } else {
                        pendingShare = payload
                    }
                } catch (_: Exception) {}
            }
            return
        }

        // 3. Shared Text / URL (Chrome, YouTube, Spotify, etc.)
        if (!mime.startsWith("text/")) return
        val sharedText = intent.getStringExtra(Intent.EXTRA_TEXT)?.trim() ?: ""
        val sharedSubject = intent.getStringExtra(Intent.EXTRA_SUBJECT)?.trim() ?: ""
        if (sharedText.isEmpty()) return

        val payload = mapOf(
            "event" to "share",
            "text" to sharedText,
            "subject" to sharedSubject,
            "packageName" to callerPkg,
        )

        if (emitLive && eventSink != null) {
            mainHandler.post { eventSink?.success(payload) }
        } else {
            pendingShare = payload
        }
    }

    private fun currentLauncherIcon(): String {
        val pm = applicationContext.packageManager
        for ((id, className) in LAUNCHER_ALIASES) {
            val state = pm.getComponentEnabledSetting(ComponentName(packageName, className))
            if (state == PackageManager.COMPONENT_ENABLED_STATE_ENABLED) {
                return id
            }
        }
        return "classic"
    }

    private fun applyLauncherIcon(iconId: String): Boolean {
        val targetKey = if (LAUNCHER_ALIASES.containsKey(iconId)) iconId else "classic"
        val targetClass = LAUNCHER_ALIASES[targetKey] ?: return false
        return try {
            val pm = applicationContext.packageManager
            // Enable the target alias FIRST so the app always retains an active LAUNCHER entry
            pm.setComponentEnabledSetting(
                ComponentName(packageName, targetClass),
                PackageManager.COMPONENT_ENABLED_STATE_ENABLED,
                PackageManager.DONT_KILL_APP,
            )
            for ((id, className) in LAUNCHER_ALIASES) {
                if (id != targetKey) {
                    pm.setComponentEnabledSetting(
                        ComponentName(packageName, className),
                        PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
                        PackageManager.DONT_KILL_APP,
                    )
                }
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    override fun onDestroy() {
        runCatching { multicastLock?.release() }
        multicastLock = null
        stopRinging()
        ioExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun hasBluetoothConnectPermission(): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.S ||
            checkSelfPermission(android.Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED
}
