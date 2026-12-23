package com.minecraftserver.manager;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Build;
import android.os.PersistableBundle;
import android.util.SparseArray;

/**
 * Controllo periodico a basso consumo tramite JobScheduler nativo (API 26+, zero dipendenze esterne).
 * Eseguito dal sistema nelle finestre Doze insieme alle altre app: nessun ForegroundService attivo e
 * nessun socket aperto 24/7 nelle modalità Eco o Smart (a server spento). In 24/7 riaccende l'ascolto se è caduto.
 */
public class MonitorPollJobService extends JobService {

    private static final int JOB_ID_POLL = 4101;
    private static final int JOB_ID_FOLLOW = 4102; // dopo un comando del widget: segue lo stato finché è definitivo
    private static final String EXTRA_STARTED_AT = "started_at";
    private static final String PREFS_NAME = "MinecraftControllerPrefs";
    private static final String PREF_JOB_INTERVAL = "monitor_job_interval_ms";
    private static final long MIN_INTERVAL_MS = 15L * 60L * 1000L; // 15 minuti (minimo Android JobScheduler)

    /** Un lavoro per ogni job: controllo periodico e stato dopo un comando possono girare insieme. */
    private final SparseArray<Worker> mWorkers = new SparseArray<>();

    public static void schedule(Context ctx, long intervalMs) {
        if (ctx == null) return;
        long effInterval = Math.max(MIN_INTERVAL_MS, intervalMs);
        try {
            JobScheduler js = (JobScheduler) ctx.getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js == null) return;
            SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
            long savedInterval = prefs.getLong(PREF_JOB_INTERVAL, -1L);
            if (savedInterval == effInterval && js.getPendingJob(JOB_ID_POLL) != null) {
                return; // già programmato con lo stesso intervallo: non resettare il timer periodico
            }
            JobInfo info = new JobInfo.Builder(
                    JOB_ID_POLL,
                    new ComponentName(ctx.getApplicationContext(), MonitorPollJobService.class)
            )
                    .setPeriodic(effInterval)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setPersisted(true)
                    .build();
            if (js.schedule(info) == JobScheduler.RESULT_SUCCESS) {
                prefs.edit().putLong(PREF_JOB_INTERVAL, effInterval).apply();
            }
        } catch (Exception ignored) {}
    }

    public static void cancel(Context ctx) {
        if (ctx == null) return;
        try {
            JobScheduler js = (JobScheduler) ctx.getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js != null) js.cancel(JOB_ID_POLL);
            ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .edit().remove(PREF_JOB_INTERVAL).apply();
        } catch (Exception ignored) {}
    }

    /**
     * Dopo Avvia/Riavvia/Ferma dal widget: rilegge lo stato finché è definitivo. Fatto da un job perché, senza l'ascolto
     * continuo, Android congela il processo pochi secondi dopo il tocco e il widget restava su "Avvio...".
     */
    static void scheduleFollow(Context ctx) {
        try {
            JobScheduler js = (JobScheduler) ctx.getSystemService(Context.JOB_SCHEDULER_SERVICE);
            if (js == null) return;
            PersistableBundle extras = new PersistableBundle();
            extras.putLong(EXTRA_STARTED_AT, System.currentTimeMillis());
            JobInfo.Builder b = new JobInfo.Builder(JOB_ID_FOLLOW,
                    new ComponentName(ctx.getApplicationContext(), MonitorPollJobService.class))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setExtras(extras);
            if (Build.VERSION.SDK_INT >= 31) b.setExpedited(true); // l'ha chiesto l'utente: parte subito
            js.schedule(b.build());
        } catch (Exception ignored) {}
    }

    @Override
    public boolean onStartJob(final JobParameters params) {
        Worker w = new Worker(params);
        mWorkers.put(params.getJobId(), w);
        w.start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        Worker w = mWorkers.get(params.getJobId());
        mWorkers.remove(params.getJobId());
        if (w != null) {
            w.mCancelled = true;
            w.interrupt();
        }
        return true;
    }

    private final class Worker extends Thread {
        private final JobParameters mParams;
        volatile boolean mCancelled = false;

        Worker(JobParameters params) {
            mParams = params;
        }

        @Override
        public void run() {
            try {
                Context appCtx = getApplicationContext();
                I18n.ensure(appCtx);
                PcTls.install(appCtx);
                if (mParams.getJobId() == JOB_ID_FOLLOW) {
                    ServerWidgetProvider.followServerState(appCtx,
                            mParams.getExtras().getLong(EXTRA_STARTED_AT, 0L), () -> mCancelled);
                } else {
                    poll(appCtx);
                }
            } catch (Exception ignored) {
            } finally {
                try {
                    jobFinished(mParams, false);
                } catch (Exception ignored) {}
            }
        }

        private void poll(Context appCtx) {
            ServerMonitorService.ensureChannels(appCtx);
            if (ServerMonitorService.getPushTopic(appCtx).isEmpty()) {
                cancel(appCtx);
                return;
            }
            if (!mCancelled && !ServerMonitorService.isServiceRunning()) {
                ServerMonitorService.pollNtfyOnceBlocking(appCtx, false);
            }
            // Smart: chiede al PC se il server è acceso, per accendere o spegnere l'ascolto continuo
            // (il PC non manda avvisi di avvio e di arresto, e prima lo stato cambiava solo aprendo l'app)
            if (!mCancelled && ServerMonitorService.getMonitorMode(appCtx) == ServerMonitorService.MONITOR_MODE_SMART) {
                int activity = ServerWidgetProvider.fetchServerActivity(appCtx);
                // Job fermato da Android a metà (es. rete persa): la mancata risposta non dice niente del PC
                if (activity >= 0 || !mCancelled) ServerMonitorService.onServerProbe(appCtx, activity);
            }
            // Ascolto continuo richiesto ma spento (processo chiuso, avvio rifiutato da Android): si riprova. Prima in
            // 24/7 restava spento fino all'apertura dell'app
            if (!mCancelled && ServerMonitorService.shouldRunForeground(appCtx) && !ServerMonitorService.isServiceRunning()) {
                ServerMonitorService.syncMonitoring(appCtx, false);
            }
            if (!mCancelled) {
                ServerMonitorService.checkUpdateViaHttpIfDue(appCtx);
            }
        }
    }
}
