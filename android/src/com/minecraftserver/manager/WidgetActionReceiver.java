package com.minecraftserver.manager;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;

import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Pulsanti Avvia / Riavvia / Ferma del widget. Ricevitore non esportato (android:exported="false"): ci arrivano solo
 * i PendingIntent del widget. Prima i comandi passavano dal ricevitore del widget, che deve essere esportato, e
 * qualunque app installata sul telefono poteva accendere, spegnere o riavviare il server col token salvato.
 */
public class WidgetActionReceiver extends BroadcastReceiver {

    /** Android concede 10 secondi a un tocco sul widget: dopo segnala l'app come bloccata. */
    private static final long MAX_HOLD_MS = 8000;

    /**
     * Tiene attivo il processo finché il comando è partito: senza l'ascolto continuo Android può congelarlo appena
     * onReceive finisce. Le riletture dello stato le fa poi MonitorPollJobService.
     */
    private Runnable holdProcess() {
        final PendingResult result = goAsync();
        final AtomicBoolean done = new AtomicBoolean(false);
        final Runnable finish = () -> {
            if (result != null && done.compareAndSet(false, true)) result.finish();
        };
        new Handler(Looper.getMainLooper()).postDelayed(finish, MAX_HOLD_MS);
        return finish;
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent != null ? intent.getAction() : null;
        if (action == null) return;
        PcTls.install(context);
        if (ServerWidgetProvider.ACTION_WIDGET_START.equals(action)) {
            ServerWidgetProvider.sendServerActionAsync(context, "/api/server/start", "POST", "{}", holdProcess());
        } else if (ServerWidgetProvider.ACTION_WIDGET_RESTART.equals(action)) {
            ServerWidgetProvider.sendServerActionAsync(context, "/api/server/restart", "POST", "{\"countdown\":0,\"reason\":\"Riavvio rapido da Widget Android\"}", holdProcess());
        } else if (ServerWidgetProvider.ACTION_WIDGET_STOP.equals(action)) {
            ServerWidgetProvider.sendServerActionAsync(context, "/api/server/stop", "POST", "{\"force\":false,\"reason\":\"Arresto rapido da Widget Android\"}", holdProcess());
        }
    }
}
