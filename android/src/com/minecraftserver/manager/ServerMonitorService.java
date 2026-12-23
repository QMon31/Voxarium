package com.minecraftserver.manager;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.ConnectivityManager;
import android.net.Network;
import android.os.BatteryManager;
import android.os.Build;
import android.os.IBinder;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class ServerMonitorService extends Service {

    public static final String ACTION_START = "com.minecraftserver.manager.START_MONITOR";
    public static final String ACTION_STOP = "com.minecraftserver.manager.STOP_MONITOR";
    public static final String ACTION_RESTART = "com.minecraftserver.manager.RESTART_MONITOR";
    public static final String PREF_PUSH_TOPIC = "push_topic";

    /** Profili energetici di monitoraggio in background. */
    public static final String PREF_MONITOR_MODE = "monitor_mode";
    public static final int MONITOR_MODE_ECO = 0;    // JobScheduler ogni 15 min, nessun ForegroundService
    public static final int MONITOR_MODE_SMART = 1;  // Stream live solo a server acceso; Eco a server spento
    public static final int MONITOR_MODE_LIVE = 2;   // Stream live 24/7
    public static final String PREF_SERVER_ACTIVE = "monitor_server_active";
    /** Android ha rifiutato l'ascolto continuo in background (manca l'esclusione dall'ottimizzazione batteria). */
    public static final String PREF_LIVE_BLOCKED = "monitor_live_blocked";

    private static final String PREFS_NAME = "MinecraftControllerPrefs";
    private static final String PREF_LAST_UPDATE_CHECK = "last_update_check_ts";
    private static final long JOB_POLL_INTERVAL_MS = 15L * 60L * 1000L;      // 15 minuti
    private static final long UPDATE_CHECK_INTERVAL_MS = 12L * 3600L * 1000L; // 12 ore

    private static final Object NTFY_MSG_LOCK = new Object();
    private static volatile boolean sServiceRunning = false;

    /**
     * Topic ntfy ricevuto dal PC al login. Vuoto finché il PC non ne ha inviato uno: in quel caso l'app non ascolta
     * nessun topic (un topic fisso nel codice farebbe ricevere a ogni installazione le notifiche di un altro PC).
     */
    private static long sNextNtfyPollAt = 0;

    /**
     * Al massimo una lettura "poll" di ntfy.sh al minuto per tutta l'app: prima ogni chiamata fallita al PC ne avviava
     * una, e decine di richieste al minuto dallo stesso IP fanno bloccare l'IP da ntfy.sh (anche per gli altri dispositivi di casa).
     */
    public static synchronized boolean tryAcquireNtfyPoll() {
        long now = System.currentTimeMillis();
        if (now < sNextNtfyPollAt) return false;
        sNextNtfyPollAt = now + 60000;
        return true;
    }

    public static String getPushTopic(Context ctx) {
        String t = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).getString(PREF_PUSH_TOPIC, "");
        return (t != null && t.matches("[A-Za-z0-9_-]{1,64}")) ? t : "";
    }

    public static boolean isServiceRunning() {
        return sServiceRunning;
    }

    /**
     * Profilo scelto. Predefinito Smart: avvisi istantanei mentre il server è acceso (quando servono: crash, lag,
     * memoria), nessuna connessione continua a server spento. Prima era Eco, e dopo l'aggiornamento tutti i telefoni
     * passavano senza avviso da avvisi istantanei a un controllo ogni 15 minuti (ore, col telefono fermo).
     */
    public static int getMonitorMode(Context ctx) {
        int m = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).getInt(PREF_MONITOR_MODE, MONITOR_MODE_SMART);
        if (m < MONITOR_MODE_ECO || m > MONITOR_MODE_LIVE) return MONITOR_MODE_SMART;
        return m;
    }

    /** L'app è esclusa dall'ottimizzazione batteria: da Android 12 serve per accendere l'ascolto continuo in background. */
    public static boolean isBatteryExempt(Context ctx) {
        try {
            android.os.PowerManager pm = (android.os.PowerManager) ctx.getSystemService(Context.POWER_SERVICE);
            return pm != null && pm.isIgnoringBatteryOptimizations(ctx.getPackageName());
        } catch (Exception e) {
            return false;
        }
    }

    private static final String PREF_PROBE_FAILS = "monitor_probe_fails";
    /** Ultimo segno di vita del PC: stato letto dall'app o dal controllo periodico, oppure avviso firmato (ora del PC). */
    private static final String PREF_PC_SEEN_AT = "monitor_pc_seen_at";
    /** Ascolto tenuto acceso col PC non raggiungibile: al massimo 3 ore dall'ultimo segno di vita del PC. */
    private static final long UNREACHABLE_KEEP_MS = 3L * 3600L * 1000L;
    /** ntfy manda una riga ogni 45 secondi circa: senza righe da 10 minuti l'ascolto non sta funzionando. */
    private static final long STREAM_ALIVE_MS = 10L * 60L * 1000L;
    /** Ultima riga ricevuta dall'ascolto continuo (0: nessuna da quando il processo è partito). */
    private static volatile long sStreamLineAt = 0;

    private static void markPcSeen(SharedPreferences prefs, long at) {
        long when = Math.min(at, System.currentTimeMillis());
        // Al massimo una scrittura al minuto: l'app aperta legge lo stato ogni pochi secondi
        if (Math.abs(when - prefs.getLong(PREF_PC_SEEN_AT, 0L)) < 60000L) return;
        prefs.edit().putLong(PREF_PC_SEEN_AT, when).apply();
    }

    /**
     * Risposta del PC al controllo periodico (profilo Smart): 1 server acceso, 0 spento o in pausa, -1 PC non raggiunto.
     * Un solo controllo senza risposta può essere la rete del telefono che cambia. Da due in poi il server conta come
     * spento, tranne se era acceso e l'ascolto di ntfy funziona: fuori casa senza accesso da internet il PC non si
     * raggiunge mai, ma i suoi avvisi arrivano (prima l'ascolto si spegneva dopo 30 minuti e un crash si sapeva tardi).
     * Vale per 3 ore dall'ultimo segno di vita, così un PC spento non tiene acceso l'ascolto tutta la notte.
     */
    static void onServerProbe(Context ctx, int activity) {
        if (ctx == null) return;
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        if (activity < 0) {
            int fails = prefs.getInt(PREF_PROBE_FAILS, 0) + 1;
            prefs.edit().putInt(PREF_PROBE_FAILS, fails).apply();
            if (fails < 2) return;
            long now = System.currentTimeMillis();
            long silence = now - prefs.getLong(PREF_PC_SEEN_AT, 0L);
            boolean listening = sServiceRunning && Math.abs(now - sStreamLineAt) < STREAM_ALIVE_MS;
            if (isServerActive(ctx) && listening && silence >= 0 && silence < UNREACHABLE_KEEP_MS) return;
            applyServerState(ctx, false);
            return;
        }
        if (prefs.getInt(PREF_PROBE_FAILS, 0) != 0) prefs.edit().putInt(PREF_PROBE_FAILS, 0).apply();
        onServerStateObserved(ctx, activity == 1);
    }

    public static void setMonitorMode(Context ctx, int mode) {
        int clean = (mode < MONITOR_MODE_ECO || mode > MONITOR_MODE_LIVE) ? MONITOR_MODE_ECO : mode;
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit().putInt(PREF_MONITOR_MODE, clean).apply();
        syncMonitoring(ctx, false);
    }

    public static boolean isServerActive(Context ctx) {
        return ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).getBoolean(PREF_SERVER_ACTIVE, false);
    }

    public static boolean shouldRunForeground(Context ctx) {
        if (getPushTopic(ctx).isEmpty()) return false;
        int mode = getMonitorMode(ctx);
        if (mode == MONITOR_MODE_LIVE) return true;
        return mode == MONITOR_MODE_SMART && isServerActive(ctx);
    }

    /**
     * Aggiorna lo stato del server per la modalità Smart: accende lo stream live quando il server è attivo
     * e lo spegne automaticamente quando si arresta o va in pausa Eco, passando al controllo JobScheduler.
     */
    public static void onServerStateObserved(Context ctx, boolean active) {
        if (ctx == null) return;
        markPcSeen(ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE), System.currentTimeMillis());
        applyServerState(ctx, active);
    }

    private static void applyServerState(Context ctx, boolean active) {
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        boolean prev = prefs.getBoolean(PREF_SERVER_ACTIVE, false);
        if (prev != active) {
            prefs.edit().putBoolean(PREF_SERVER_ACTIVE, active).apply();
        }
        if (getMonitorMode(ctx) == MONITOR_MODE_SMART) {
            boolean wantLive = active && !getPushTopic(ctx).isEmpty();
            if (wantLive != sServiceRunning) {
                syncMonitoring(ctx, false);
            }
        }
    }

    public static void stopMonitorServiceQuietly(Context ctx) {
        if (ctx == null || !sServiceRunning) return;
        try {
            ctx.getApplicationContext().stopService(new Intent(ctx.getApplicationContext(), ServerMonitorService.class));
        } catch (Exception ignored) {}
    }

    /**
     * Coordina ForegroundService e JobScheduler in base al profilo batteria scelto e al topic configurato.
     * - Senza topic: tutto spento (niente servizio inutile in background).
     * - Eco: solo JobScheduler ogni 15 min, zero ForegroundService.
     * - Smart: ForegroundService solo se il server è attivo; JobScheduler ogni 15 min come riserva/stato spento.
     * - 24/7: ForegroundService continuo; JobScheduler ogni 15 min riaccende l'ascolto se Android lo ha chiuso (prima
     *   ogni 12 ore e senza riaccenderlo). Con l'ascolto attivo il job non interroga ntfy.
     */
    public static void syncMonitoring(Context ctx, boolean restartStream) {
        if (ctx == null) return;
        Context appCtx = ctx.getApplicationContext();
        String topic = getPushTopic(appCtx);
        if (topic.isEmpty()) {
            MonitorPollJobService.cancel(appCtx);
            stopMonitorServiceQuietly(appCtx);
            return;
        }

        int mode = getMonitorMode(appCtx);
        boolean wantLive = (mode == MONITOR_MODE_LIVE) || (mode == MONITOR_MODE_SMART && isServerActive(appCtx));

        MonitorPollJobService.schedule(appCtx, JOB_POLL_INTERVAL_MS);

        if (wantLive) {
            if (!restartStream && sServiceRunning) return;
            try {
                Intent serviceIntent = new Intent(appCtx, ServerMonitorService.class);
                serviceIntent.setAction(restartStream ? ACTION_RESTART : ACTION_START);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    appCtx.startForegroundService(serviceIntent);
                } else {
                    appCtx.startService(serviceIntent);
                }
            } catch (Exception e) {
                // Android 12+ impedisce l'avvio in background senza l'esclusione dall'ottimizzazione batteria:
                // resta il controllo ogni 15 minuti, e le Impostazioni lo dicono (txtMonitorModeDesc)
                appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit()
                        .putBoolean(PREF_LIVE_BLOCKED, true).apply();
            }
        } else {
            stopMonitorServiceQuietly(appCtx);
        }
    }

    private static final String CHANNEL_SERVICE = "mc_monitor_service";
    /**
     * Ogni notifica ha un gruppo suo. Senza, Android 15 unisce "Monitoraggio attivo" e gli avvisi in un gruppo
     * automatico: toccandolo chiuso si apriva l'app dalla Home invece che nella sezione dell'avviso.
     */
    private static final String GROUP_MONITOR = "vx_monitor";
    private static final String CHANNEL_CRASH = "mc_crash_alerts";
    static final String CHANNEL_UPDATES = "mc_update_alerts";
    private static final String CHANNEL_BACKUP = "mc_backup_alerts";
    private static final String CHANNEL_ALERTS = "mc_general_alerts";

    private static final int NOTIF_SERVICE_ID = 2001;
    private static final int NOTIF_CRASH_ID = 1001;
    private static final int NOTIF_UPDATE_ID = 1002;
    private static final int NOTIF_BACKUP_ID = 1003;
    private static final int NOTIF_GENERAL_BASE_ID = 3000;

    private Thread mSseThread;
    private volatile boolean mIsRunning = false;
    private volatile int mGeneration = 0;
    private volatile HttpURLConnection mStreamConn;
    // true mentre il thread aspetta prima di riprovare: solo allora il ritorno della rete lo sveglia
    private volatile boolean mWaitingToReconnect = false;
    private ConnectivityManager.NetworkCallback mNetCallback;

    @Override
    public void onCreate() {
        super.onCreate();
        I18n.ensure(this);
        PcTls.install(this);
        createChannels();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_RESTART.equals(intent.getAction())) {
            stopMonitoring(); // il topic è cambiato: chiude l'ascolto attuale e lo riapre qui sotto sul nuovo topic
        }
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            stopMonitoring();
            stopSelf();
            return START_NOT_STICKY;
        }

        // Su Android 8+ startForegroundService() richiede startForeground() prima di stopSelf()
        if (!startForegroundServiceNotification()) {
            stopMonitoring();
            stopSelf();
            return START_NOT_STICKY;
        }

        if (!shouldRunForeground(this)) {
            stopMonitoring();
            stopSelf();
            return START_NOT_STICKY;
        }

        startPushListener();
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        stopMonitoring();
        super.onDestroy();
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        // Alcuni produttori chiudono il processo quando l'app viene tolta dalle recenti: riprogramma l'avvio del servizio
        // solo se la modalità scelta richiede lo stream live. Su Android 12+ basta START_STICKY / JobScheduler.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S || !shouldRunForeground(this)) {
            super.onTaskRemoved(rootIntent);
            return;
        }
        try {
            Intent restart = new Intent(getApplicationContext(), ServerMonitorService.class);
            restart.setAction(ACTION_START);
            PendingIntent pi = PendingIntent.getForegroundService(
                    getApplicationContext(), 77, restart,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            android.app.AlarmManager am = (android.app.AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am != null) {
                am.set(android.app.AlarmManager.ELAPSED_REALTIME_WAKEUP,
                        android.os.SystemClock.elapsedRealtime() + 2000, pi);
            }
        } catch (Exception ignored) {}
        super.onTaskRemoved(rootIntent);
    }

    private void createChannels() {
        ensureChannels(this);
    }

    /** Canali di notifica dell'app: unica definizione, usata dal servizio, da JobScheduler e dalla schermata principale. */
    static void ensureChannels(Context ctx) {
        I18n.ensure(ctx);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm == null) return;
            // Canali delle versioni precedenti: uno mai usato, l'altro doppione di CHANNEL_UPDATES
            nm.deleteNotificationChannel("mc_critical_channel");
            nm.deleteNotificationChannel("mc_updates_channel");

            NotificationChannel chanService = new NotificationChannel(
                    CHANNEL_SERVICE,
                    I18n.t("notif.servizio_monitor_minecraft"),
                    NotificationManager.IMPORTANCE_MIN
            );
            chanService.setDescription(I18n.t("notif.canale_silente_background_monitoraggio"));
            chanService.setShowBadge(false);
            nm.createNotificationChannel(chanService);

            NotificationChannel chanCrash = new NotificationChannel(
                    CHANNEL_CRASH,
                    I18n.t("notif.crash_allarmi_critici"),
                    NotificationManager.IMPORTANCE_HIGH
            );
            chanCrash.setDescription(I18n.t("notif.notifiche_prioritarie_crash_o_arresti"));
            chanCrash.enableVibration(true);
            chanCrash.enableLights(true);
            chanCrash.setLightColor(Color.RED);
            nm.createNotificationChannel(chanCrash);

            NotificationChannel chanUpdate = new NotificationChannel(
                    CHANNEL_UPDATES,
                    I18n.t("notif.nuovi_aggiornamenti_server"),
                    NotificationManager.IMPORTANCE_DEFAULT
            );
            chanUpdate.setDescription(I18n.t("notif.avvisi_nuove_versioni_o_release_dell"));
            nm.createNotificationChannel(chanUpdate);

            NotificationChannel chanBackup = new NotificationChannel(
                    CHANNEL_BACKUP,
                    I18n.t("notif.backup_manutenzione"),
                    NotificationManager.IMPORTANCE_DEFAULT
            );
            chanBackup.setDescription(I18n.t("notif.notifiche_backup_completati_o"));
            nm.createNotificationChannel(chanBackup);

            NotificationChannel chanAlerts = new NotificationChannel(
                    CHANNEL_ALERTS,
                    I18n.t("notif.avvisi_generali_connessione"),
                    NotificationManager.IMPORTANCE_DEFAULT
            );
            chanAlerts.setDescription(I18n.t("notif.notifiche_generali_dal_server"));
            nm.createNotificationChannel(chanAlerts);
        }
    }

    /** Le notifiche riportano all'app già aperta (con la sezione giusta) invece di aprirne una seconda copia. */
    private static final int OPEN_APP_FLAGS = Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP;

    private boolean startForegroundServiceNotification() {
        Intent notificationIntent = new Intent(this, MainActivity.class);
        notificationIntent.addFlags(OPEN_APP_FLAGS);
        PendingIntent pendingIntent = PendingIntent.getActivity(
                this,
                0,
                notificationIntent,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
        );

        Notification.Builder builder;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            builder = new Notification.Builder(this, CHANNEL_SERVICE);
        } else {
            builder = new Notification.Builder(this);
        }

        builder.setContentTitle("Voxarium")
                .setContentText(I18n.t("notif.monitoraggio_attivo_ricezione"))
                .setSmallIcon(R.drawable.ic_stat_voxarium)
                .setContentIntent(pendingIntent)
                .setOngoing(true);

        // Da Android 12 il sistema può rifiutare l'avvio in primo piano quando riavvia il servizio con l'app chiusa
        // (ForegroundServiceStartNotAllowedException): prima l'app si chiudeva per errore, ora il servizio si ferma
        // e riparte alla prossima apertura dell'app o tramite JobScheduler
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                try {
                    startForeground(NOTIF_SERVICE_ID, builder.setGroup(GROUP_MONITOR).build(), android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
                } catch (IllegalArgumentException t) {
                    startForeground(NOTIF_SERVICE_ID, builder.setGroup(GROUP_MONITOR).build());
                }
            } else {
                startForeground(NOTIF_SERVICE_ID, builder.setGroup(GROUP_MONITOR).build());
            }
            return true;
        } catch (RuntimeException e) {
            return false;
        }
    }

    private void startPushListener() {
        if (mIsRunning) return;
        mIsRunning = true;
        sServiceRunning = true;
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().remove(PREF_LIVE_BLOCKED).apply();
        final int myGen = ++mGeneration;

        initialSyncFromNtfy();

        mSseThread = new Thread(new Runnable() {
            @Override
            public void run() {
                SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
                // Attesa crescente tra le riconnessioni (5 s → 5 min): riconnessioni troppo frequenti fanno bloccare l'IP da ntfy.sh
                long backoffMs = 5000;
                while (mIsRunning && myGen == mGeneration) {
                    if (!shouldRunForeground(ServerMonitorService.this)) {
                        stopSelf();
                        break;
                    }
                    long connectedAt = 0;
                    HttpURLConnection conn = null;
                    String topic = getPushTopic(ServerMonitorService.this);
                    if (topic.isEmpty()) {
                        stopSelf();
                        break;
                    }
                    try {
                        String lastId = prefs.getString("ntfy_last_msg_id", "");
                        String since = lastId.isEmpty() ? "10m" : lastId;
                        URL url = new URL("https://ntfy.sh/" + topic + "/json?since=" + since);
                        conn = (HttpURLConnection) url.openConnection();
                        mStreamConn = conn;
                        conn.setRequestMethod("GET");
                        conn.setConnectTimeout(15000);
                        conn.setReadTimeout(180000); // 3 minuti: riduce riconnessioni TLS inutili su reti mobili lente
                        conn.setRequestProperty("Accept", "application/x-ndjson");

                        InputStream is = conn.getInputStream();
                        connectedAt = System.currentTimeMillis();
                        BufferedReader reader = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8));
                        String line;

                        while (mIsRunning && myGen == mGeneration && (line = reader.readLine()) != null) {
                            sStreamLineAt = System.currentTimeMillis();
                            processNtfyLine(ServerMonitorService.this, line);
                        }
                    } catch (Exception ignored) {
                    } finally {
                        if (conn != null) conn.disconnect();
                    }
                    if (!(mIsRunning && myGen == mGeneration)) break;
                    if (!shouldRunForeground(ServerMonitorService.this)) {
                        stopSelf();
                        break;
                    }
                    // Connessione rimasta aperta a lungo = rete sana: si riparte dall'attesa minima
                    if (connectedAt > 0 && System.currentTimeMillis() - connectedAt > 60000) backoffMs = 5000;
                    mWaitingToReconnect = true;
                    // Niente PARTIAL_WAKE_LOCK durante lo sleep (evita consumo CPU a schermo spento):
                    // al ritorno della rete mNetCallback.onAvailable() interrompe subito l'attesa.
                    try {
                        Thread.sleep(backoffMs);
                        backoffMs = Math.min(backoffMs * 2, 300000);
                    } catch (InterruptedException e) {
                        backoffMs = 5000; // rete tornata: si riprova subito, ripartendo dall'attesa minima
                    } finally {
                        mWaitingToReconnect = false;
                    }
                }
            }
        });
        mSseThread.start();
        registerNetworkCallback();
    }

    /**
     * Singola lettura rapida (poll=1) da ntfy.sh usata da MonitorPollJobService (modalità Eco/Smart)
     * e dal pulsante "Invia notifica di prova" quando il servizio live non è attivo.
     */
    public static void pollNtfyOnceBlocking(Context ctx, boolean force) {
        if (ctx == null) return;
        Context appCtx = ctx.getApplicationContext();
        String topic = getPushTopic(appCtx);
        if (topic.isEmpty()) return;
        if (!force && !tryAcquireNtfyPoll()) return;

        HttpURLConnection conn = null;
        try {
            SharedPreferences prefs = appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
            String lastId = prefs.getString("ntfy_last_msg_id", "");
            String since = lastId.isEmpty() ? "30m" : lastId;
            URL url = new URL("https://ntfy.sh/" + topic + "/json?poll=1&since=" + since);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(8000);
            conn.setRequestProperty("Accept", "application/x-ndjson");
            if (conn.getResponseCode() == 200) {
                BufferedReader reader = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                String line;
                while ((line = reader.readLine()) != null) {
                    processNtfyLine(appCtx, line);
                }
                reader.close();
            }
        } catch (Exception ignored) {
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    public static void pollNtfyOnceAsync(final Context ctx, final boolean force) {
        if (ctx == null) return;
        final Context appCtx = ctx.getApplicationContext();
        new Thread(new Runnable() {
            @Override
            public void run() {
                I18n.ensure(appCtx);
                PcTls.install(appCtx);
                ensureChannels(appCtx);
                pollNtfyOnceBlocking(appCtx, force);
            }
        }).start();
    }

    /** Elabora una singola riga NDJSON ricevuta da ntfy.sh (condivisa tra stream live e JobScheduler). */
    static void processNtfyLine(Context ctx, String rawLine) {
        if (ctx == null || rawLine == null) return;
        String line = rawLine.trim();
        if (line.isEmpty()) return;
        try {
            JSONObject msgObj = new JSONObject(line);
            String event = msgObj.optString("event", "");
            if (!"message".equals(event)) return;

            Context appCtx = ctx.getApplicationContext();
            SharedPreferences prefs = appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
            String msgId = msgObj.optString("id", "");
            if (!msgId.isEmpty()) {
                synchronized (NTFY_MSG_LOCK) {
                    String lastId = prefs.getString("ntfy_last_msg_id", "");
                    if (msgId.equals(lastId)) return;
                    prefs.edit().putString("ntfy_last_msg_id", msgId).apply();
                }
            }

            // Extract and update connection addresses automatically
            extractAndUpdateServerUrls(appCtx, msgObj);

            String title = msgObj.optString("title", I18n.t("notif.avviso_server_minecraft"));
            String message = msgObj.optString("message", "");

            boolean isNetworkSync = false;
            if (msgObj.has("tags")) {
                Object tObj = msgObj.opt("tags");
                if (tObj instanceof JSONArray) {
                    JSONArray tArr = (JSONArray) tObj;
                    for (int k = 0; k < tArr.length(); k++) {
                        String item = tArr.optString(k, "");
                        if ("network_sync".equalsIgnoreCase(item) || "silent".equalsIgnoreCase(item)) {
                            isNetworkSync = true;
                            break;
                        }
                    }
                } else if (tObj instanceof String) {
                    String sTags = (String) tObj;
                    if (sTags.contains("network_sync") || sTags.contains("silent")) {
                        isNetworkSync = true;
                    }
                }
            }

            String lowerTitle = title.toLowerCase(Locale.ROOT);
            String lowerMsg = message.toLowerCase(Locale.ROOT);
            if (lowerTitle.contains("sincronizzato") || lowerTitle.contains("indirizzo") || lowerTitle.contains("network_sync") ||
                lowerMsg.contains("nuovo indirizzo") || (lowerMsg.contains("sig=") && lowerMsg.contains("lan:"))) {
                isNetworkSync = true;
            }

            if (isNetworkSync) {
                // Sincronizzazione 100% invisibile e silenziosa in background: nessuna notifica a schermo
                return;
            }
            if (!isAlertAuthentic(appCtx, msgObj)) {
                // Avviso senza firma valida del proprio PC (o più vecchio di 24 ore): scartato
                return;
            }
            // Ora vera dell'avviso (firmata dal PC): letto ore dopo, prima sembrava appena successo
            long when = Math.min(alertTimeMs(msgObj), System.currentTimeMillis());
            markPcSeen(prefs, Math.max(when, prefs.getLong(PREF_PC_SEEN_AT, 0L)));

            if (lowerTitle.contains("backup") || lowerTitle.contains("ripristino")) {
                // Solo dal titolo ("Backup Server Completato!", "Ripristino Completato!"): prima
                // bastava la parola nel testo e finivano tra i backup anche "Modalità Eco: ...
                // Backup in corso" e "Spazio Disco Critico ... I backup potrebbero non andare"
                triggerBackupNotification(appCtx, title, message, when);
            } else if (lowerTitle.contains("warning") || lowerTitle.contains("crash") || lowerTitle.contains("errore")) {
                triggerCrashNotification(appCtx, title, message, when);
            } else if (lowerTitle.contains("aggiornamento") || lowerTitle.contains("update") || lowerTitle.contains("nuova versione")) {
                triggerUpdateNotification(appCtx, title, message, when);
            } else {
                // Tutti gli altri messaggi (avvio/arresto server, giocatori, notifica di prova...) non vanno persi
                triggerGeneralAlertNotification(appCtx, title, message, when, msgId);
            }

            updateSmartStateFromAlert(appCtx, lowerTitle, lowerMsg);
            ServerWidgetProvider.refreshStatusAsync(appCtx);
        } catch (Exception ignored) {}
    }

    /**
     * In modalità Smart: spegne lo stream live quando il server si ferma, va in pausa Eco o sospende il riavvio
     * dopo crash ripetuti; lo riattiva se arriva un avviso di avvio del server.
     */
    private static void updateSmartStateFromAlert(Context ctx, String lowerTitle, String lowerMsg) {
        if (getMonitorMode(ctx) != MONITOR_MODE_SMART) return;
        String combined = lowerTitle + " " + lowerMsg;
        if (combined.contains("riavvio automatico sospeso")
                || combined.contains("server spento")
                || combined.contains("server arrestato")
                || combined.contains("server offline")
                || combined.contains("messo in pausa")
                || combined.contains("in pausa eco")
                || combined.contains("server in pausa")
                || combined.contains("resta spento")) {
            onServerStateObserved(ctx, false);
        } else if (combined.contains("server online")
                || combined.contains("server avviato")
                || combined.contains("server risvegliato")
                || combined.contains("server è online")) {
            onServerStateObserved(ctx, true);
        }
    }

    /**
     * Quando torna una rete (fine di un periodo senza segnale, Wi-Fi ritrovato) l'ascolto riparte subito invece di
     * aspettare la fine dell'attesa crescente, che dopo un'assenza lunga arriva a 5 minuti. Mentre la connessione è
     * attiva non succede nulla, quindi le richieste a ntfy.sh non aumentano.
     */
    private void registerNetworkCallback() {
        if (mNetCallback != null || Build.VERSION.SDK_INT < Build.VERSION_CODES.N) return;
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm == null) return;
            mNetCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    Thread t = mSseThread;
                    if (t != null && mWaitingToReconnect) t.interrupt();
                }
            };
            cm.registerDefaultNetworkCallback(mNetCallback);
        } catch (Exception e) {
            mNetCallback = null;
        }
    }

    private void unregisterNetworkCallback() {
        if (mNetCallback == null) return;
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.unregisterNetworkCallback(mNetCallback);
        } catch (Exception ignored) {}
        mNetCallback = null;
    }

    private void initialSyncFromNtfy() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                HttpURLConnection conn = null;
                String topic = getPushTopic(ServerMonitorService.this);
                if (topic.isEmpty() || !tryAcquireNtfyPoll()) return;
                try {
                    URL url = new URL("https://ntfy.sh/" + topic + "/json?poll=1&since=24h");
                    conn = (HttpURLConnection) url.openConnection();
                    conn.setRequestMethod("GET");
                    conn.setConnectTimeout(6000);
                    conn.setReadTimeout(6000);
                    if (conn.getResponseCode() == 200) {
                        BufferedReader reader = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                        String line;
                        while ((line = reader.readLine()) != null) {
                            line = line.trim();
                            if (line.isEmpty()) continue;
                            try {
                                JSONObject msgObj = new JSONObject(line);
                                if ("message".equals(msgObj.optString("event", ""))) {
                                    extractAndUpdateServerUrls(ServerMonitorService.this, msgObj);
                                }
                            } catch (Exception ignored) {}
                        }
                        reader.close();
                    }
                } catch (Exception ignored) {
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }
        }).start();
    }

    /**
     * Indirizzo di casa del PC nei messaggi firmati. Prima per le reti 10.x.x.x si pretendevano due punti dopo il 10: non
     * si trovava mai, la firma non tornava e il nuovo indirizzo veniva scartato (stessa espressione in MainActivity).
     */
    private static final Pattern LOCAL_URL_PATTERN = Pattern.compile(
            "http://(?:192\\.168|10\\.[0-9]{1,3}|172\\.(?:1[6-9]|2[0-9]|3[01]))\\.[0-9]{1,3}\\.[0-9]{1,3}:[0-9]+");

    private static void extractAndUpdateServerUrls(Context ctx, JSONObject msgObj) {
        if (ctx == null || msgObj == null) return;
        String directLocal = "";
        String directRemote = "";
        String sig = "";

        String message = msgObj.optString("message", "");
        String title = msgObj.optString("title", "");
        String click = msgObj.optString("click", "");
        StringBuilder sb = new StringBuilder();
        if (!click.isEmpty()) sb.append(" ").append(click);
        if (!message.isEmpty()) sb.append(" ").append(message);
        if (!title.isEmpty()) sb.append(" ").append(title);
        JSONArray actions = msgObj.optJSONArray("actions");
        if (actions != null) {
            for (int i = 0; i < actions.length(); i++) {
                JSONObject act = actions.optJSONObject(i);
                if (act != null && act.has("url")) sb.append(" ").append(act.optString("url", ""));
            }
        }
        String allText = sb.toString();

        Matcher mRem = PcTls.REMOTE_URL_PATTERN.matcher(allText);
        if (mRem.find()) directRemote = mRem.group().replaceAll("/+$", "");
        Matcher mLoc = LOCAL_URL_PATTERN.matcher(allText);
        if (mLoc.find()) directLocal = mLoc.group().replaceAll("/+$", "");
        Matcher mSig = Pattern.compile("sig=([0-9a-fA-F]{64})").matcher(allText);
        if (mSig.find()) sig = mSig.group(1);
        String fp = "";
        Matcher mFp = Pattern.compile("fp=([0-9a-fA-F]{0,64})").matcher(allText);
        if (mFp.find()) fp = mFp.group(1);

        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String secret = prefs.getString("push_secret", "");

        // Senza il segreto ricevuto dal PC (login non ancora fatto) gli indirizzi si aggiornano solo via LAN (/api/network).
        // Messaggi senza firma, con firma errata o più vecchi dell'ultimo accettato: scartati
        if (!acceptAddressMessage(ctx, secret, directRemote, directLocal, fp, sig, allText)) {
            return;
        }
        PcTls.saveFingerprint(ctx, fp); // impronta accettata solo con firma valida

        String foundRemote = null;
        if (!directRemote.isEmpty() && PcTls.REMOTE_URL_PATTERN.matcher(directRemote).matches()) {
            foundRemote = directRemote.replaceAll("/+$", "");
        }

        String foundLocal = null;
        if (!directLocal.isEmpty()) {
            foundLocal = directLocal.replaceAll("/+$", "");
        }

        boolean changed = false;
        Intent broadcastIntent = new Intent("com.minecraftserver.manager.URL_UPDATED");

        if (foundRemote != null && !foundRemote.isEmpty()) {
            String currentRemote = prefs.getString("remote_url", "");
            if (!foundRemote.equalsIgnoreCase(currentRemote)) {
                prefs.edit().putString("remote_url", foundRemote).apply();
                broadcastIntent.putExtra("remote_url", foundRemote);
                changed = true;
            }
        }

        if (foundLocal != null && !foundLocal.isEmpty()) {
            String currentLocal = prefs.getString("local_url", "");
            if (!foundLocal.equalsIgnoreCase(currentLocal)) {
                prefs.edit().putString("local_url", foundLocal).apply();
                broadcastIntent.putExtra("local_url", foundLocal);
                changed = true;
            }
        }

        if (changed) {
            broadcastIntent.setPackage(ctx.getPackageName());
            ctx.sendBroadcast(broadcastIntent);
        }
    }

    private void stopMonitoring() {
        mIsRunning = false;
        sServiceRunning = false;
        mGeneration++;
        unregisterNetworkCallback();
        final HttpURLConnection c = mStreamConn;
        mStreamConn = null;
        if (c != null) {
            // disconnect() sblocca readLine(); fatto su un thread separato per non fare rete sul thread principale
            new Thread(new Runnable() {
                @Override
                public void run() {
                    try { c.disconnect(); } catch (Exception ignored) {}
                }
            }).start();
        }
        if (mSseThread != null) {
            mSseThread.interrupt();
            mSseThread = null;
        }
    }

    /**
     * Gli avvisi del PC portano i tag "ts-<secondi>" e "sig-<HMAC-SHA256(push_secret, titolo\nmessaggio\nts)>":
     * chi conosce solo il nome del topic non può mandare avvisi falsi, e uno vecchio non può essere rimandato.
     */
    private static boolean isAlertAuthentic(Context ctx, JSONObject msgObj) {
        String secret = ctx.getSharedPreferences(PREFS_NAME, MODE_PRIVATE).getString("push_secret", "");
        JSONArray tags = msgObj.optJSONArray("tags");
        if (secret.isEmpty() || tags == null) return false;
        String ts = "", sig = "";
        for (int i = 0; i < tags.length(); i++) {
            String t = tags.optString(i, "");
            if (t.startsWith("ts-")) ts = t.substring(3);
            else if (t.startsWith("sig-")) sig = t.substring(4).toLowerCase(Locale.ROOT);
        }
        if (!ts.matches("\\d{1,12}") || !sig.matches("[0-9a-f]{64}")) return false;
        if (Math.abs(System.currentTimeMillis() / 1000L - Long.parseLong(ts)) > 24L * 3600L) return false;
        String expected = hmacSha256Hex(secret, msgObj.optString("title", "") + "\n" + msgObj.optString("message", "") + "\n" + ts);
        return java.security.MessageDigest.isEqual(sig.getBytes(StandardCharsets.UTF_8), expected.getBytes(StandardCharsets.UTF_8));
    }

    /** Ora dell'avviso dal tag "ts-<secondi>", già verificato da isAlertAuthentic. */
    private static long alertTimeMs(JSONObject msgObj) {
        JSONArray tags = msgObj.optJSONArray("tags");
        for (int i = 0; tags != null && i < tags.length(); i++) {
            String t = tags.optString(i, "");
            if (t.matches("ts-\\d{1,12}")) return Long.parseLong(t.substring(3)) * 1000L;
        }
        return System.currentTimeMillis();
    }

    /** Ora (secondi, orologio del PC) dell'ultimo messaggio con gli indirizzi accettato. */
    static final String PREF_URL_MSG_TS = "ntfy_url_msg_ts";

    /**
     * Messaggio del PC con indirizzi e impronta del certificato: firmato con push_secret e non più vecchio dell'ultimo
     * accettato. Dalla 4.21.1 il PC aggiunge "ts=<secondi> | sig2=HMAC(url|lan|fp|ts)": chi conosce il nome del topic
     * non può rimandare un messaggio vecchio (con un IP pubblico che intanto può essere passato a qualcun altro).
     * Il formato senza ora (sig) vale solo finché dal PC non è arrivato un messaggio col nuovo formato.
     */
    static synchronized boolean acceptAddressMessage(Context ctx, String secret, String remote, String local, String fp,
                                                     String sig, String allText) {
        if (secret == null || secret.isEmpty() || sig == null || sig.isEmpty()) return false;
        String signed = remote + "|" + local + "|" + fp;
        SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        long lastTs = prefs.getLong(PREF_URL_MSG_TS, 0L);
        Matcher mTs = Pattern.compile("(?:^|\\s)ts=(\\d{1,12})\\b").matcher(allText);
        Matcher mSig2 = Pattern.compile("sig2=([0-9a-fA-F]{64})").matcher(allText);
        if (mTs.find() && mSig2.find()) {
            long ts = Long.parseLong(mTs.group(1));
            String expected = hmacSha256Hex(secret, signed + "|" + ts);
            String got = mSig2.group(1).toLowerCase(Locale.ROOT);
            if (!java.security.MessageDigest.isEqual(got.getBytes(StandardCharsets.UTF_8), expected.getBytes(StandardCharsets.UTF_8))) return false;
            if (ts < lastTs || ts > System.currentTimeMillis() / 1000L + 24L * 3600L) return false;
            if (ts > lastTs) prefs.edit().putLong(PREF_URL_MSG_TS, ts).apply();
            return true;
        }
        if (lastTs > 0) return false;   // il PC manda già l'ora: un messaggio senza è vecchio o rimandato
        String expected = hmacSha256Hex(secret, signed);
        return java.security.MessageDigest.isEqual(sig.toLowerCase(Locale.ROOT).getBytes(StandardCharsets.UTF_8),
                expected.getBytes(StandardCharsets.UTF_8));
    }

    private static String hmacSha256Hex(String key, String data) {
        try {
            javax.crypto.Mac mac = javax.crypto.Mac.getInstance("HmacSHA256");
            mac.init(new javax.crypto.spec.SecretKeySpec(key.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            byte[] h = mac.doFinal(data.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            for (byte b : h) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            return "";
        }
    }

    private static void triggerCrashNotification(Context ctx, String title, String message, long when) {
        try {
            Intent notificationIntent = new Intent(ctx, MainActivity.class);
            notificationIntent.putExtra("target_section", 4); // Console
            notificationIntent.addFlags(OPEN_APP_FLAGS);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    ctx,
                    1,
                    notificationIntent,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
            );

            Notification.Builder builder;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                builder = new Notification.Builder(ctx, CHANNEL_CRASH);
            } else {
                builder = new Notification.Builder(ctx);
            }

            builder.setContentTitle(I18n.fromPc(title))
                    .setContentText(I18n.fromPc(message))
                    .setStyle(new Notification.BigTextStyle().bigText(I18n.fromPc(message)))
                    .setSmallIcon(R.drawable.ic_stat_voxarium)
                    .setWhen(when)
                    .setShowWhen(true)
                    .setContentIntent(pendingIntent)
                    .setAutoCancel(true)
                    .setPriority(Notification.PRIORITY_MAX)
                    .setCategory(Notification.CATEGORY_ERROR);

            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                nm.notify(NOTIF_CRASH_ID, builder.setGroup("vx_crash").build());
            }
            vibrateAlert(ctx);
        } catch (Exception ignored) {}
    }

    private static void triggerUpdateNotification(Context ctx, String title, String message, long when) {
        if (!Flavor.SELF_UPDATE) return;
        try {
            Intent notificationIntent = new Intent(ctx, MainActivity.class);
            notificationIntent.putExtra("target_section", 9); // Impostazioni dell'app (rotella), con gli aggiornamenti
            notificationIntent.putExtra("check_update", true);
            notificationIntent.addFlags(OPEN_APP_FLAGS);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    ctx,
                    2,
                    notificationIntent,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
            );

            Notification.Builder builder;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                builder = new Notification.Builder(ctx, CHANNEL_UPDATES);
            } else {
                builder = new Notification.Builder(ctx);
            }

            builder.setContentTitle(I18n.fromPc(title))
                    .setContentText(I18n.fromPc(message))
                    .setStyle(new Notification.BigTextStyle().bigText(I18n.fromPc(message)))
                    .setSmallIcon(R.drawable.ic_stat_voxarium)
                    .setWhen(when)
                    .setShowWhen(true)
                    .setContentIntent(pendingIntent)
                    .setAutoCancel(true);

            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                nm.notify(NOTIF_UPDATE_ID, builder.setGroup("vx_update").build());
            }
            vibrateAlertShort(ctx);
        } catch (Exception ignored) {}
    }

    private static void triggerBackupNotification(Context ctx, String title, String message, long when) {
        try {
            Intent notificationIntent = new Intent(ctx, MainActivity.class);
            notificationIntent.putExtra("target_section", 0); // Stato server
            notificationIntent.addFlags(OPEN_APP_FLAGS);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    ctx,
                    3,
                    notificationIntent,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
            );

            Notification.Builder builder;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                builder = new Notification.Builder(ctx, CHANNEL_BACKUP);
            } else {
                builder = new Notification.Builder(ctx);
            }

            builder.setContentTitle(I18n.fromPc(title))
                    .setContentText(I18n.fromPc(message))
                    .setStyle(new Notification.BigTextStyle().bigText(I18n.fromPc(message)))
                    .setSmallIcon(R.drawable.ic_stat_voxarium)
                    .setWhen(when)
                    .setShowWhen(true)
                    .setContentIntent(pendingIntent)
                    .setAutoCancel(true);

            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                nm.notify(NOTIF_BACKUP_ID, builder.setGroup("vx_backup").build());
            }
            vibrateAlertShort(ctx);
        } catch (Exception ignored) {}
    }

    private static void triggerGeneralAlertNotification(Context ctx, String title, String message, long when, String msgId) {
        try {
            Intent notificationIntent = new Intent(ctx, MainActivity.class);
            notificationIntent.addFlags(OPEN_APP_FLAGS);
            PendingIntent pendingIntent = PendingIntent.getActivity(
                    ctx,
                    4,
                    notificationIntent,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
            );

            Notification.Builder builder;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                builder = new Notification.Builder(ctx, CHANNEL_ALERTS);
            } else {
                builder = new Notification.Builder(ctx);
            }

            builder.setContentTitle(I18n.fromPc(title))
                    .setContentText(I18n.fromPc(message))
                    .setStyle(new Notification.BigTextStyle().bigText(I18n.fromPc(message)))
                    .setSmallIcon(R.drawable.ic_stat_voxarium)
                    .setWhen(when)
                    .setShowWhen(true)
                    .setContentIntent(pendingIntent)
                    .setAutoCancel(true);

            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                // Dall'ID del messaggio: prima erano i millesimi dell'ora (1000 valori) e un avviso poteva sostituirne un altro
                int hash = (msgId.isEmpty() ? title + when : msgId).hashCode();
                int id = NOTIF_GENERAL_BASE_ID + (hash & 0x3fffffff);
                nm.notify(id, builder.setGroup("vx_alert_" + id).build());
            }
        } catch (Exception ignored) {}
    }

    private static void vibrateAlertShort(Context ctx) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                VibratorManager vm = (VibratorManager) ctx.getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
                if (vm != null) vm.getDefaultVibrator().vibrate(VibrationEffect.createOneShot(120, VibrationEffect.DEFAULT_AMPLITUDE));
            } else {
                Vibrator v = (Vibrator) ctx.getSystemService(Context.VIBRATOR_SERVICE);
                if (v != null) v.vibrate(120);
            }
        } catch (Exception ignored) {}
    }

    private static void vibrateAlert(Context ctx) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                VibratorManager vm = (VibratorManager) ctx.getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
                if (vm != null) vm.getDefaultVibrator().vibrate(VibrationEffect.createWaveform(new long[]{0, 200, 100, 300}, -1));
            } else {
                Vibrator v = (Vibrator) ctx.getSystemService(Context.VIBRATOR_SERVICE);
                if (v != null) v.vibrate(new long[]{0, 200, 100, 300}, -1);
            }
        } catch (Exception ignored) {}
    }

    private static int installedVersionCode(Context ctx) {
        try {
            android.content.pm.PackageInfo pi = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0);
            return Build.VERSION.SDK_INT >= 28 ? (int) pi.getLongVersionCode() : pi.versionCode;
        } catch (Exception e) {
            return 0;
        }
    }

    private static boolean isBatteryLow(Context ctx) {
        try {
            Intent status = ctx.registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
            if (status == null) return false;
            int plugged = status.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0);
            if (plugged != 0) return false;
            int level = status.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
            int scale = status.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
            return level >= 0 && scale > 0 && (level * 100 / scale) < 20;
        } catch (Exception ignored) {
            return false;
        }
    }

    /**
     * Controllo aggiornamenti APK a basso consumo: eseguito da MonitorPollJobService al massimo ogni 12 ore
     * (invece di 144 volte al giorno ogni 10 minuti) e saltato se la batteria è sotto il 20% e non in carica.
     */
    static void checkUpdateViaHttpIfDue(Context ctx) {
        if (!Flavor.SELF_UPDATE || ctx == null) return;
        try {
            SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
            long now = System.currentTimeMillis();
            long lastCheck = prefs.getLong(PREF_LAST_UPDATE_CHECK, 0L);
            if (now - lastCheck < UPDATE_CHECK_INTERVAL_MS) return;
            if (isBatteryLow(ctx)) return;
            // Se il PC non risponde si riprova tra un'ora (prima tra 12 ore: un PC spento al momento sbagliato
            // faceva perdere l'avviso di aggiornamento per mezza giornata). Con risposta, tra 12 ore.
            prefs.edit().putLong(PREF_LAST_UPDATE_CHECK, now - UPDATE_CHECK_INTERVAL_MS + 3600L * 1000L).apply();

            String localUrl = prefs.getString("local_url", "").replaceAll("/+$", "");
            String remoteUrl = prefs.getString("remote_url", "").replaceAll("/+$", "");
            int currentCode = installedVersionCode(ctx);
            if (currentCode <= 0) return;
            int lastNotified = prefs.getInt("last_notified_update_code", 0);

            String[] candidates = new String[]{localUrl, remoteUrl};
            for (String base : candidates) {
                if (base.isEmpty()) continue;
                HttpURLConnection conn = null;
                try {
                    URL url = new URL(base + "/static/version.json");
                    conn = (HttpURLConnection) url.openConnection();
                    conn.setRequestMethod("GET");
                    conn.setConnectTimeout(4000);
                    conn.setReadTimeout(4000);
                    if (conn.getResponseCode() == 200) {
                        BufferedReader r = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                        StringBuilder sb = new StringBuilder();
                        String l;
                        while ((l = r.readLine()) != null) sb.append(l);
                        r.close();
                        JSONObject obj = new JSONObject(sb.toString());
                        prefs.edit().putLong(PREF_LAST_UPDATE_CHECK, now).apply();
                        int serverCode = obj.optInt("version_code", 0);
                        String vName = obj.optString("version_name", "nuova");
                        String notes = obj.optString("release_notes", I18n.t("app.miglioramenti_generali"));
                        if (serverCode > currentCode && serverCode != lastNotified) {
                            prefs.edit().putInt("last_notified_update_code", serverCode).apply();
                            String vClean = (vName != null && vName.startsWith("v")) ? vName : ("v" + vName);
                            triggerUpdateNotification(ctx, I18n.t("app.aggiornamento_disponibile", vClean), notes, now);
                        }
                        conn.disconnect();
                        break;
                    }
                } catch (Exception ignored) {
                } finally {
                    if (conn != null) conn.disconnect();
                }
            }
        } catch (Exception ignored) {}
    }
}
