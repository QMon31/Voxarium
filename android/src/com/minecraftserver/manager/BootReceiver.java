package com.minecraftserver.manager;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null) return;
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action) || 
            "android.intent.action.QUICKBOOT_POWERON".equals(action) ||
            "com.htc.intent.action.QUICKBOOT_POWERON".equals(action) ||
            Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)) {
            
            // In modalità Eco (o Smart a server spento) JobScheduler persiste da solo al riavvio senza
            // tenere acceso alcun ForegroundService; syncMonitoring avvia lo stream live solo se richiesto.
            // Aggiornamento dell'app: Android ferma il servizio e prima gli avvisi non arrivavano finché non la si
            // riapriva. Da questi due messaggi Android permette l'avvio in primo piano (tipo specialUse) anche con
            // l'app chiusa; se lo rifiuta, syncMonitoring lascia il controllo ogni 15 minuti.
            ServerMonitorService.syncMonitoring(context.getApplicationContext(), false);
        }
    }
}
