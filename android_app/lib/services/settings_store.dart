import 'package:shared_preferences/shared_preferences.dart';

/// Runtime override for where the bridge is actually reached (not persisted).
///
/// When the Wi‑Fi route to the PC is blocked, BridgeClient opens the Bluetooth
/// tunnel and points every URL at the tunnel's local port (`127.0.0.1:PORT`).
/// TLS pinning and token auth are unchanged — the tunnel only carries bytes.
class BridgeRoute {
  BridgeRoute._();
  static String? host;
  static int? port;
  static String label = 'Wi‑Fi';

  /// Why the last Bluetooth attempt failed (shown in Settings), or null.
  static String? btError;

  /// Optional second route for heavy traffic (desktop stream, file transfer):
  /// a Wi‑Fi Direct link, used while light/latency‑sensitive traffic stays on
  /// [host]/[port] (e.g. Bluetooth). Null = everything uses the main route.
  static String? bulkHost;
  static int? bulkPort;

  static void setBulk(String? h, int? p) {
    bulkHost = h;
    bulkPort = p;
  }

  /// "Bluetooth + Wi‑Fi Direct", "Wi‑Fi Direct", "Wi‑Fi", ...
  static String get description => bulkHost != null && label != 'Wi‑Fi Direct' ? '$label + Wi‑Fi Direct' : label;

  static void direct({String why = 'Wi‑Fi'}) {
    host = null;
    port = null;
    label = why;
    bulkHost = null;
    bulkPort = null;
  }

  static void via(String viaHost, int viaPort, String viaLabel) {
    host = viaHost;
    port = viaPort;
    label = viaLabel;
    btError = null;
  }
}

class WizardSettings {
  const WizardSettings({
    this.host = '192.168.1.100',
    this.port = 7842,
    this.token = '',
    this.demoMode = true,
    this.notifyOnComplete = true,
    this.defaultMode = 'auto',
    this.defaultEffort = 'high',
    this.relayNotifications = true,
    this.relayCalls = true,
    this.syncOmarchyTheme = true,
    this.themeOverride = 'tokyo-night',
    this.cachedThemeJson = '',
    this.autoSyncClipboard = false,
    this.useTls = true,
    this.tlsFingerprint = '',
    this.tailscaleHost = '',
    this.vitalsNotification = true,
    this.avatarStyle = 'classic',
    this.launcherIcon = 'classic',
    this.keepAliveBackground = true,
    this.btAddress = '',
    this.btName = '',
    this.autoTailscale = true,
  });

  final String host;
  final int port;
  final String token;
  final bool demoMode;
  final bool notifyOnComplete;
  final String defaultMode;
  final String defaultEffort;
  final bool relayNotifications;
  final bool relayCalls;
  final bool syncOmarchyTheme;
  final String themeOverride;
  final String cachedThemeJson;
  final bool autoSyncClipboard;
  final bool useTls;
  final String tlsFingerprint;
  final String tailscaleHost;
  final bool vitalsNotification;
  final String avatarStyle;
  final String launcherIcon;
  final bool keepAliveBackground;

  /// Bonded Bluetooth device (the PC) used as fallback when Wi‑Fi can't reach the bridge.
  final String btAddress;
  final String btName;

  /// When nothing local reaches the PC, start the Tailscale app's VPN and use
  /// the PC's Tailscale address.
  final bool autoTailscale;

  /// Where connections actually go: the Bluetooth tunnel when active, else host:port.
  String get effectiveHost => BridgeRoute.host ?? host;
  int get effectivePort => BridgeRoute.port ?? port;

  String get httpScheme => useTls ? 'https' : 'http';
  String get wsScheme => useTls ? 'wss' : 'ws';

  String get httpBaseUrl => '$httpScheme://$effectiveHost:$effectivePort';
  String get wsUrl => '$wsScheme://$effectiveHost:$effectivePort/ws';
  String get terminalWsUrl => '$wsScheme://$effectiveHost:$effectivePort/ws/terminal';
  String get desktopWsUrl => '$wsScheme://$effectiveHost:$effectivePort/ws/desktop';

  /// Heavy traffic goes over the bulk route (Wi‑Fi Direct) when there is one.
  String get bulkHost => BridgeRoute.bulkHost ?? effectiveHost;
  int get bulkPort => BridgeRoute.bulkPort ?? effectivePort;
  String get bulkHttpBaseUrl => '$httpScheme://$bulkHost:$bulkPort';
  String get desktopStreamWsUrl => '$wsScheme://$bulkHost:$bulkPort/ws/desktop';

  WizardSettings copyWith({
    String? host,
    int? port,
    String? token,
    bool? demoMode,
    bool? notifyOnComplete,
    String? defaultMode,
    String? defaultEffort,
    bool? relayNotifications,
    bool? relayCalls,
    bool? syncOmarchyTheme,
    String? themeOverride,
    String? cachedThemeJson,
    bool? autoSyncClipboard,
    bool? useTls,
    String? tlsFingerprint,
    String? tailscaleHost,
    bool? vitalsNotification,
    String? avatarStyle,
    String? launcherIcon,
    bool? keepAliveBackground,
    String? btAddress,
    String? btName,
    bool? autoTailscale,
  }) {
    return WizardSettings(
      host: host ?? this.host,
      port: port ?? this.port,
      token: token ?? this.token,
      demoMode: demoMode ?? this.demoMode,
      notifyOnComplete: notifyOnComplete ?? this.notifyOnComplete,
      defaultMode: defaultMode ?? this.defaultMode,
      defaultEffort: defaultEffort ?? this.defaultEffort,
      relayNotifications: relayNotifications ?? this.relayNotifications,
      relayCalls: relayCalls ?? this.relayCalls,
      syncOmarchyTheme: syncOmarchyTheme ?? this.syncOmarchyTheme,
      themeOverride: themeOverride ?? this.themeOverride,
      cachedThemeJson: cachedThemeJson ?? this.cachedThemeJson,
      autoSyncClipboard: autoSyncClipboard ?? this.autoSyncClipboard,
      useTls: useTls ?? this.useTls,
      tlsFingerprint: tlsFingerprint ?? this.tlsFingerprint,
      tailscaleHost: tailscaleHost ?? this.tailscaleHost,
      vitalsNotification: vitalsNotification ?? this.vitalsNotification,
      avatarStyle: avatarStyle ?? this.avatarStyle,
      launcherIcon: launcherIcon ?? this.launcherIcon,
      keepAliveBackground: keepAliveBackground ?? this.keepAliveBackground,
      btAddress: btAddress ?? this.btAddress,
      btName: btName ?? this.btName,
      autoTailscale: autoTailscale ?? this.autoTailscale,
    );
  }
}

class SettingsStore {
  static const _keyHost = 'wizard_host';
  static const _keyPort = 'wizard_port';
  static const _keyToken = 'wizard_token';
  static const _keyDemo = 'wizard_demo';
  static const _keyNotify = 'wizard_notify';
  static const _keyMode = 'wizard_mode';
  static const _keyEffort = 'wizard_effort';
  static const _keyRelayNotif = 'wizard_relay_notifications';
  static const _keyRelayCalls = 'wizard_relay_calls';
  static const _keySyncTheme = 'wizard_sync_omarchy_theme';
  static const _keyThemeOverride = 'wizard_theme_override';
  static const _keyCachedTheme = 'wizard_cached_theme_json';
  static const _keyAutoClip = 'wizard_auto_sync_clipboard';
  static const _keyUseTls = 'wizard_use_tls';
  static const _keyTlsFp = 'wizard_tls_fingerprint';
  static const _keyTailscaleHost = 'wizard_tailscale_host';
  static const _keyVitalsNotif = 'wizard_vitals_notification';
  static const _keyAvatarStyle = 'wizard_avatar_style';
  static const _keyLauncherIcon = 'wizard_launcher_icon';
  static const _keyKeepAlive = 'wizard_keep_alive_bg';
  static const _keyBtAddress = 'omalink_bt_address';
  static const _keyBtName = 'omalink_bt_name';
  static const _keyAutoTailscale = 'omalink_auto_tailscale';

  Future<WizardSettings> load() async {
    final prefs = await SharedPreferences.getInstance();
    return WizardSettings(
      host: prefs.getString(_keyHost) ?? '192.168.1.100',
      port: prefs.getInt(_keyPort) ?? 7842,
      token: prefs.getString(_keyToken) ?? '',
      demoMode: prefs.getBool(_keyDemo) ?? true,
      notifyOnComplete: prefs.getBool(_keyNotify) ?? true,
      defaultMode: prefs.getString(_keyMode) ?? 'auto',
      defaultEffort: prefs.getString(_keyEffort) ?? 'high',
      relayNotifications: prefs.getBool(_keyRelayNotif) ?? true,
      relayCalls: prefs.getBool(_keyRelayCalls) ?? true,
      syncOmarchyTheme: prefs.getBool(_keySyncTheme) ?? true,
      themeOverride: prefs.getString(_keyThemeOverride) ?? 'tokyo-night',
      cachedThemeJson: prefs.getString(_keyCachedTheme) ?? '',
      autoSyncClipboard: prefs.getBool(_keyAutoClip) ?? false,
      useTls: prefs.getBool(_keyUseTls) ?? true,
      tlsFingerprint: prefs.getString(_keyTlsFp) ?? '',
      tailscaleHost: prefs.getString(_keyTailscaleHost) ?? '',
      vitalsNotification: prefs.getBool(_keyVitalsNotif) ?? true,
      avatarStyle: prefs.getString(_keyAvatarStyle) ?? 'classic',
      launcherIcon: prefs.getString(_keyLauncherIcon) ?? 'classic',
      keepAliveBackground: prefs.getBool(_keyKeepAlive) ?? true,
      btAddress: prefs.getString(_keyBtAddress) ?? '',
      btName: prefs.getString(_keyBtName) ?? '',
      autoTailscale: prefs.getBool(_keyAutoTailscale) ?? true,
    );
  }

  Future<void> save(WizardSettings settings) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyHost, settings.host);
    await prefs.setInt(_keyPort, settings.port);
    await prefs.setString(_keyToken, settings.token);
    await prefs.setBool(_keyDemo, settings.demoMode);
    await prefs.setBool(_keyNotify, settings.notifyOnComplete);
    await prefs.setString(_keyMode, settings.defaultMode);
    await prefs.setString(_keyEffort, settings.defaultEffort);
    await prefs.setBool(_keyRelayNotif, settings.relayNotifications);
    await prefs.setBool(_keyRelayCalls, settings.relayCalls);
    await prefs.setBool(_keySyncTheme, settings.syncOmarchyTheme);
    await prefs.setString(_keyThemeOverride, settings.themeOverride);
    await prefs.setString(_keyCachedTheme, settings.cachedThemeJson);
    await prefs.setBool(_keyAutoClip, settings.autoSyncClipboard);
    await prefs.setBool(_keyUseTls, settings.useTls);
    await prefs.setString(_keyTlsFp, settings.tlsFingerprint);
    await prefs.setString(_keyTailscaleHost, settings.tailscaleHost);
    await prefs.setBool(_keyVitalsNotif, settings.vitalsNotification);
    await prefs.setString(_keyAvatarStyle, settings.avatarStyle);
    await prefs.setString(_keyLauncherIcon, settings.launcherIcon);
    await prefs.setBool(_keyKeepAlive, settings.keepAliveBackground);
    await prefs.setString(_keyBtAddress, settings.btAddress);
    await prefs.setString(_keyBtName, settings.btName);
    await prefs.setBool(_keyAutoTailscale, settings.autoTailscale);
  }
}
