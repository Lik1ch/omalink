import 'package:flutter/scheduler.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import '../services/bridge_client.dart';
import '../services/continuity_service.dart';
import '../services/notification_service.dart';
import '../services/settings_store.dart';
import '../theme/wizard_theme.dart';
import '../widgets/avatar_picker_panel.dart';

class SettingsScreen extends StatefulWidget {
  const SettingsScreen({
    super.key,
    required this.client,
  });

  final BridgeClient client;

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  late final TextEditingController _hostController;
  late final TextEditingController _portController;
  late final TextEditingController _tokenController;
  late final TextEditingController _fpController;
  late bool _demoMode;
  late bool _notifyOnComplete;
  late bool _useTls;
  bool _obscureToken = true;
  bool _discovering = false;
  List<DiscoveredBridge> _discovered = const [];

  @override
  void initState() {
    super.initState();
    final s = widget.client.settings;
    _hostController = TextEditingController(text: s.host);
    _portController = TextEditingController(text: s.port.toString());
    _tokenController = TextEditingController(text: s.token);
    _fpController = TextEditingController(text: s.tlsFingerprint);
    _demoMode = s.demoMode;
    _notifyOnComplete = s.notifyOnComplete;
    _useTls = s.useTls;
    _shown = _snapshot(s);
    widget.client.addListener(_syncFromClient);
  }

  /// Connection fields as last copied from the client into the text fields.
  late String _shown;

  String _snapshot(WizardSettings s) =>
      '${s.host}\u0000${s.port}\u0000${s.token}\u0000${s.tlsFingerprint}\u0000${s.useTls}\u0000${s.demoMode}';

  /// Pairing (QR / pasted link) changes settings outside this screen. Refresh the
  /// fields so the screen shows them — and so "Save & Connect" can't overwrite the
  /// new pairing with stale field values.
  void _syncFromClient() {
    if (!mounted) return;
    if (SchedulerBinding.instance.schedulerPhase == SchedulerPhase.persistentCallbacks) {
      WidgetsBinding.instance.addPostFrameCallback((_) => _syncFromClient());
      return;
    }
    final s = widget.client.settings;
    final now = _snapshot(s);
    if (now == _shown) {
      setState(() {}); // still refresh status text (transport, errors)
      return;
    }
    _shown = now;
    setState(() {
      _hostController.text = s.host;
      _portController.text = s.port.toString();
      _tokenController.text = s.token;
      _fpController.text = s.tlsFingerprint;
      _useTls = s.useTls;
      _demoMode = s.demoMode;
    });
  }

  @override
  void dispose() {
    widget.client.removeListener(_syncFromClient);
    _hostController.dispose();
    _portController.dispose();
    _tokenController.dispose();
    _fpController.dispose();
    super.dispose();
  }

  Future<void> _saveAndConnect() async {
    final port = int.tryParse(_portController.text.trim()) ?? 7842;
    final next = widget.client.settings.copyWith(
      host: _hostController.text.trim(),
      port: port,
      token: _tokenController.text.trim(),
      demoMode: _demoMode,
      notifyOnComplete: _notifyOnComplete,
      useTls: _useTls,
      tlsFingerprint: _fpController.text.trim(),
    );
    await widget.client.updateSettings(next);
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
          _demoMode
              ? 'Demo Familiar Mode enabled ✨'
              : 'Connecting to Omarchy bridge at ${next.httpBaseUrl}...',
        ),
      ),
    );
  }

  Future<void> _pickBluetoothPc() async {
    final continuity = ContinuityService.instance;
    if (!await continuity.btHasPermission()) {
      await continuity.btRequestPermission();
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Allow "Nearby devices", then tap Choose PC again.')),
      );
      return;
    }
    final devices = await continuity.btBondedDevices();
    if (!mounted) return;
    if (devices.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('No paired devices. Turn Bluetooth on and pair your PC first.')),
      );
      return;
    }
    final picked = await showDialog<Map<String, String>>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: const Text('Which one is your PC?'),
        children: devices
            .map((d) => SimpleDialogOption(
                  onPressed: () => Navigator.of(ctx).pop(d),
                  child: Text('${d['name']}\n${d['address']}'),
                ))
            .toList(),
      ),
    );
    if (picked == null || !mounted) return;
    await widget.client.updateSettings(
      widget.client.settings.copyWith(btAddress: picked['address'], btName: picked['name']),
    );
    if (mounted) setState(() {});
  }

  Future<void> _clearBluetoothPc() async {
    await ContinuityService.instance.btTunnelStop();
    await widget.client.updateSettings(widget.client.settings.copyWith(btAddress: '', btName: ''));
    if (mounted) setState(() {});
  }

  Future<void> _discoverLan() async {
    setState(() => _discovering = true);
    final found = await widget.client.discoverLanBridges();
    if (!mounted) return;
    setState(() {
      _discovering = false;
      _discovered = found;
    });
    if (found.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('No LAN bridges found via mDNS — check Wi-Fi or scan QR.')),
      );
    }
  }

  Future<void> _pastePairUri() async {
    final clip = await Clipboard.getData(Clipboard.kTextPlain);
    final raw = clip?.text?.trim() ?? '';
    final ok = widget.client.queuePairingUri(raw);
    if (!mounted) return;
    // A bare certificate fingerprint (64 hex chars) goes straight into the pin field.
    final fp = raw.replaceAll(RegExp(r'[\s:]'), '').toLowerCase();
    if (!ok && RegExp(r'^[0-9a-f]{64}$').hasMatch(fp)) {
      setState(() => _fpController.text = fp);
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('Certificate fingerprint pasted — tap Save & Connect.')),
      );
      return;
    }
    if (!ok) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text(
            'Copy an omalink://pair?... URI or scan the OmaLink top-bar QR.',
          ),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final status = widget.client.hostStatus;

    return SafeArea(
      child: ListView(
        padding: const EdgeInsets.fromLTRB(16, 16, 16, 28),
        children: [
          Text(
            'Sanctum Settings',
            style: TextStyle(
              color: WizardColors.textPrimary,
              fontSize: 22,
              fontWeight: FontWeight.w800,
            ),
          ),
          const SizedBox(height: 4),
          Text(
            'Pair with your Omarchy AI agent bridge & configure alerts',
            style: TextStyle(color: WizardColors.textMuted, fontSize: 13),
          ),
          const SizedBox(height: 16),
          Card(
            child: SwitchListTile(
              title: Text(
                'Demo Familiar Mode',
                style: TextStyle(
                  color: WizardColors.textPrimary,
                  fontWeight: FontWeight.w600,
                ),
              ),
              subtitle: Text(
                'Simulate agent spells & animations locally without a bridge connection.',
                style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
              ),
              activeThumbColor: WizardColors.cyanArcane,
              value: _demoMode,
              onChanged: (val) => setState(() => _demoMode = val),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    'OMARCHY BRIDGE PAIRING',
                    style: TextStyle(
                      color: WizardColors.textMuted,
                      fontSize: 11,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.1,
                    ),
                  ),
                  const SizedBox(height: 12),
                  TextField(
                    controller: _hostController,
                    enabled: !_demoMode,
                    decoration: const InputDecoration(
                      labelText: 'Omarchy Host / Tailscale IP',
                      hintText: '192.168.1.100',
                    ),
                  ),
                  const SizedBox(height: 12),
                  TextField(
                    controller: _portController,
                    enabled: !_demoMode,
                    keyboardType: TextInputType.number,
                    decoration: const InputDecoration(
                      labelText: 'Bridge Port',
                      hintText: '7842',
                    ),
                  ),
                  const SizedBox(height: 12),
                  TextField(
                    controller: _tokenController,
                    enabled: !_demoMode,
                    obscureText: _obscureToken,
                    decoration: InputDecoration(
                      labelText: 'Pairing Token (~/.config/omalink/token)',
                      suffixIcon: IconButton(
                        icon: Icon(
                          _obscureToken
                              ? Icons.visibility_outlined
                              : Icons.visibility_off_outlined,
                        ),
                        onPressed: () =>
                            setState(() => _obscureToken = !_obscureToken),
                      ),
                    ),
                  ),
                  const SizedBox(height: 12),
                  Row(
                    children: [
                      Expanded(
                        child: OutlinedButton.icon(
                          onPressed: _discovering ? null : _discoverLan,
                          icon: _discovering
                              ? const SizedBox(
                                  width: 14,
                                  height: 14,
                                  child: CircularProgressIndicator(strokeWidth: 2),
                                )
                              : const Icon(Icons.radar_rounded, size: 17),
                          label: const Text('Scan LAN (mDNS)'),
                        ),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: OutlinedButton.icon(
                          onPressed: _pastePairUri,
                          icon: const Icon(Icons.qr_code_2_rounded, size: 17),
                          label: const Text('Paste Pair URI'),
                        ),
                      ),
                    ],
                  ),
                  if (_discovered.isNotEmpty) ...[
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 6,
                      children: _discovered.map((b) {
                        return ActionChip(
                          avatar: Icon(Icons.computer_rounded, size: 16, color: WizardColors.cyanArcane),
                          label: Text('${b.name} (${b.host}:${b.port})'),
                          onPressed: () {
                            setState(() {
                              _demoMode = false;
                              _hostController.text = b.host;
                              _portController.text = b.port.toString();
                              _useTls = b.tls;
                              _fpController.text = b.fingerprint;
                            });
                          },
                        );
                      }).toList(),
                    ),
                  ],
                  if (widget.client.detectedTailscaleIp.isNotEmpty) ...[
                    const SizedBox(height: 8),
                    Align(
                      alignment: Alignment.centerLeft,
                      child: ActionChip(
                        avatar: Icon(Icons.vpn_lock_rounded, size: 16, color: WizardColors.emeraldSage),
                        label: Text('Use Tailscale IP (${widget.client.detectedTailscaleIp})'),
                        onPressed: () {
                          setState(() {
                            _demoMode = false;
                            _hostController.text = widget.client.detectedTailscaleIp;
                          });
                        },
                      ),
                    ),
                  ],
                  const SizedBox(height: 6),
                  Text(
                    'Tip: Open the Wizard icon in your Omarchy top bar → QR, and scan with your phone camera for 1-tap pairing.',
                    style: TextStyle(color: WizardColors.textMuted, fontSize: 11),
                  ),
                  const SizedBox(height: 8),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'TLS Encryption (HTTPS / WSS)',
                      style: TextStyle(color: WizardColors.textPrimary, fontSize: 14),
                    ),
                    subtitle: Text(
                      'Enable if bridge runs with --tls (optional SHA-256 cert pin).',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 11),
                    ),
                    value: _useTls,
                    onChanged: _demoMode ? null : (v) => setState(() => _useTls = v),
                  ),
                  if (_useTls) ...[
                    TextField(
                      controller: _fpController,
                      enabled: !_demoMode,
                      decoration: const InputDecoration(
                        labelText: 'Pinned TLS SHA-256 Fingerprint (optional)',
                        hintText: 'Auto-filled from QR code',
                      ),
                    ),
                    const SizedBox(height: 10),
                  ],
                  const SizedBox(height: 6),
                  FilledButton.icon(
                    onPressed: _saveAndConnect,
                    style: FilledButton.styleFrom(
                      backgroundColor: WizardColors.cyanArcane,
                      foregroundColor: WizardColors.obsidian,
                      padding: const EdgeInsets.symmetric(vertical: 14),
                    ),
                    icon: const Icon(Icons.link_rounded),
                    label: Text(
                      _demoMode ? 'Save Settings' : 'Save & Connect Bridge',
                      style: const TextStyle(fontWeight: FontWeight.w700),
                    ),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    'BLUETOOTH FALLBACK',
                    style: TextStyle(
                      color: WizardColors.textMuted,
                      fontSize: 11,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.1,
                    ),
                  ),
                  const SizedBox(height: 6),
                  Text(
                    'When Wi‑Fi can\'t reach the bridge (e.g. a router that isolates devices), '
                    'OmaLink uses a Wi‑Fi Direct link to the PC if one is up (fast), otherwise it '
                    'tunnels the same encrypted connection over Bluetooth. '
                    'Pair the phone with your PC in Android Bluetooth settings first, and run '
                    'extras/bt-tunnel/install.sh on the PC.',
                    style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                  ),
                  const SizedBox(height: 10),
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    leading: Icon(Icons.bluetooth_rounded, color: WizardColors.cyanArcane),
                    title: Text(
                      widget.client.settings.btAddress.isEmpty
                          ? 'Not configured'
                          : widget.client.settings.btName,
                      style: TextStyle(color: WizardColors.textPrimary),
                    ),
                    subtitle: Text(
                      widget.client.settings.btAddress.isEmpty
                          ? 'Wi‑Fi only'
                          : '${widget.client.settings.btAddress} · now via ${widget.client.transportLabel}'
                              '${BridgeRoute.btError != null ? '\n⚠ ${BridgeRoute.btError}' : ''}',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                  ),
                  Row(
                    children: [
                      Expanded(
                        child: OutlinedButton.icon(
                          onPressed: _demoMode ? null : _pickBluetoothPc,
                          icon: const Icon(Icons.bluetooth_searching_rounded, size: 18),
                          label: Text(widget.client.settings.btAddress.isEmpty ? 'Choose PC' : 'Change'),
                        ),
                      ),
                      if (widget.client.settings.btAddress.isNotEmpty) ...[
                        const SizedBox(width: 8),
                        Expanded(
                          child: OutlinedButton.icon(
                            onPressed: _clearBluetoothPc,
                            icon: const Icon(Icons.bluetooth_disabled_rounded, size: 18),
                            label: const Text('Turn off'),
                          ),
                        ),
                      ],
                    ],
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'Start Tailscale when away',
                      style: TextStyle(color: WizardColors.textPrimary),
                    ),
                    subtitle: Text(
                      widget.client.detectedTailscaleIp.isEmpty
                          ? 'No Tailscale address for the PC yet (install Tailscale on the PC and re-pair).'
                          : 'If nothing local reaches the PC, turn on the Tailscale VPN and use ${widget.client.detectedTailscaleIp}.',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                    value: widget.client.settings.autoTailscale,
                    onChanged: _demoMode
                        ? null
                        : (v) async {
                            await widget.client.updateSettings(
                              widget.client.settings.copyWith(autoTailscale: v),
                            );
                            if (mounted) setState(() {});
                          },
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    'TASK COMPLETION NOTIFICATIONS',
                    style: TextStyle(
                      color: WizardColors.textMuted,
                      fontSize: 11,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.1,
                    ),
                  ),
                  const SizedBox(height: 6),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'Notify when tasks complete',
                      style: TextStyle(color: WizardColors.textPrimary),
                    ),
                    subtitle: Text(
                      'Fires an Android alert when a spell finishes or fails.',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                    activeThumbColor: WizardColors.emeraldSage,
                    value: _notifyOnComplete,
                    onChanged: (val) => setState(() => _notifyOnComplete = val),
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'Silent Vitals & Agy Limits Shade',
                      style: TextStyle(color: WizardColors.textPrimary),
                    ),
                    subtitle: Text(
                      'Ongoing silent notification showing CPU, RAM, uptime, and Agy quota limits.',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                    activeThumbColor: WizardColors.cyanArcane,
                    value: widget.client.settings.vitalsNotification,
                    onChanged: (val) => widget.client.updateVitalsNotification(val),
                  ),
                  if (widget.client.settings.vitalsNotification)
                    Align(
                      alignment: Alignment.centerLeft,
                      child: OutlinedButton.icon(
                        onPressed: () async {
                          final messenger = ScaffoldMessenger.of(context);
                          await widget.client.refreshVitalsShade(forceUsage: true);
                          messenger.showSnackBar(
                            const SnackBar(content: Text('Updated silent vitals & Agy shade card')),
                          );
                        },
                        icon: const Icon(Icons.monitor_heart_outlined, size: 17),
                        label: const Text('Update Vitals Shade Now'),
                      ),
                    ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: OutlinedButton.icon(
                          onPressed: () async {
                            final ok = await NotificationService.instance
                                .requestPermission();
                            if (!context.mounted) return;
                            ScaffoldMessenger.of(context).showSnackBar(
                              SnackBar(
                                content: Text(
                                  ok
                                      ? 'Notification permission granted ✨'
                                      : 'Enable notifications in Android system settings.',
                                ),
                              ),
                            );
                          },
                          icon: const Icon(Icons.notifications_active_outlined),
                          label: const Text('Grant Permission'),
                        ),
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: FilledButton.tonalIcon(
                          onPressed: () async {
                            final err = await NotificationService.instance
                                .showTestNotification();
                            if (!context.mounted) return;
                            ScaffoldMessenger.of(context).showSnackBar(
                              SnackBar(
                                content: Text(
                                  err ?? 'Test alert sent ✨',
                                ),
                                backgroundColor:
                                    err != null ? WizardColors.coralError : null,
                              ),
                            );
                          },
                          icon: const Icon(Icons.auto_awesome),
                          label: const Text('Test Alert'),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 12),
                  Divider(color: WizardColors.borderSubtle, height: 1),
                  const SizedBox(height: 6),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'Keep Connected in Background',
                      style: TextStyle(
                        color: WizardColors.textPrimary,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    subtitle: Text(
                      'Runs a lightweight Android foreground service so the WebSocket, agent alerts, and Continuity stay live when you leave the app.',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                    activeThumbColor: WizardColors.cyanArcane,
                    value: widget.client.settings.keepAliveBackground,
                    onChanged: (val) => widget.client.setKeepAliveBackground(val),
                  ),
                  const SizedBox(height: 4),
                  SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      onPressed: () =>
                          ContinuityService.instance.openBatteryOptimizationSettings(),
                      icon: const Icon(Icons.battery_saver_rounded, size: 18),
                      label: const Text('Battery Settings (Set Unrestricted)'),
                    ),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Expanded(
                        child: Text(
                          'APPEARANCE & OMARCHY THEME',
                          style: TextStyle(
                            color: WizardColors.textMuted,
                            fontSize: 11,
                            fontWeight: FontWeight.w700,
                            letterSpacing: 1.1,
                          ),
                        ),
                      ),
                      Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          for (final dot in [
                            widget.client.activePalette.obsidian,
                            widget.client.activePalette.violetArcane,
                            widget.client.activePalette.cyanArcane,
                            widget.client.activePalette.emeraldSage,
                          ])
                            Container(
                              width: 10,
                              height: 10,
                              margin: const EdgeInsets.only(left: 4),
                              decoration: BoxDecoration(
                                color: dot,
                                shape: BoxShape.circle,
                                border: Border.all(color: WizardColors.borderSubtle),
                              ),
                            ),
                        ],
                      ),
                    ],
                  ),
                  const SizedBox(height: 6),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(
                      'Match Omarchy Desktop Theme',
                      style: TextStyle(color: WizardColors.textPrimary),
                    ),
                    subtitle: Text(
                      widget.client.settings.syncOmarchyTheme
                          ? 'Live synced: ${widget.client.activePalette.name} (${widget.client.activePalette.isLight ? 'light' : 'dark'})'
                          : 'Manual override: ${widget.client.activePalette.name}',
                      style: TextStyle(color: WizardColors.textMuted, fontSize: 12),
                    ),
                    activeThumbColor: WizardColors.cyanArcane,
                    value: widget.client.settings.syncOmarchyTheme,
                    onChanged: (val) => widget.client.updateThemePreferences(
                      syncOmarchyTheme: val,
                    ),
                  ),
                  const SizedBox(height: 6),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: [
                      for (final preset in WizardPalette.presets)
                        ChoiceChip(
                          label: Text(preset.name),
                          selected: widget.client.activePalette.slug == preset.slug,
                          selectedColor:
                              WizardColors.violetArcane.withValues(alpha: 0.28),
                          onSelected: (_) {
                            if (widget.client.settings.demoMode &&
                                widget.client.settings.syncOmarchyTheme) {
                              widget.client.sendControlAction(
                                'theme.set',
                                params: {'name': preset.name},
                              );
                            } else {
                              widget.client.updateThemePreferences(
                                syncOmarchyTheme: false,
                                themeOverride: preset.slug,
                              );
                            }
                          },
                        ),
                    ],
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: AvatarPickerPanel(client: widget.client),
            ),
          ),
          const SizedBox(height: 12),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'OMARCHY DEFAULT AGENT',
                    style: TextStyle(
                      color: WizardColors.textMuted,
                      fontSize: 11,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.1,
                    ),
                  ),
                  const SizedBox(height: 8),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: status.availableAgents.map((agent) {
                      final isDefault = agent == status.defaultAgent;
                      return ChoiceChip(
                        label: Text(agent),
                        selected: isDefault,
                        selectedColor:
                            WizardColors.violetArcane.withValues(alpha: 0.28),
                        onSelected: (_) =>
                            widget.client.setDefaultOmarchyAgent(agent),
                      );
                    }).toList(),
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}
