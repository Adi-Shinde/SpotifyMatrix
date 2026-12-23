package com.spotifymatrix.widget;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.net.Uri;
import android.widget.RemoteViews;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MatrixWidgetProvider extends AppWidgetProvider {
    public static final String ACTION_TAP = "com.spotifymatrix.widget.ACTION_TAP";
    public static final String EXTRA_PATH = "path";

    public static final String PREFS_NAME = "spotifymatrix_widget";
    public static final String KEY_BASE_URL = "base_url";
    public static final String DEFAULT_BASE_URL = "https://matrixspot.tailec6ee7.ts.net";

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();

    public static String getBaseUrl(Context context) {
        SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String url = prefs.getString(KEY_BASE_URL, DEFAULT_BASE_URL);
        if (url == null || url.trim().isEmpty()) {
            return DEFAULT_BASE_URL;
        }
        url = url.trim();
        while (url.endsWith("/")) {
            url = url.substring(0, url.length() - 1);
        }
        return url;
    }

    public static void saveBaseUrl(Context context, String rawUrl) {
        String clean = rawUrl == null ? "" : rawUrl.trim();
        if (clean.isEmpty()) {
            clean = DEFAULT_BASE_URL;
        }
        if (!clean.startsWith("http://") && !clean.startsWith("https://")) {
            clean = "https://" + clean;
        }
        while (clean.endsWith("/")) {
            clean = clean.substring(0, clean.length() - 1);
        }
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(KEY_BASE_URL, clean)
                .apply();
    }

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager, int[] appWidgetIds) {
        PendingResult result = goAsync();
        final Context appCtx = context.getApplicationContext();
        EXECUTOR.execute(() -> {
            try {
                WidgetSnapshot snap = fetchSnapshot(getBaseUrl(appCtx));
                updateAllWidgets(appCtx, snap);
            } finally {
                result.finish();
            }
        });
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        super.onReceive(context, intent);
        if (intent == null || !ACTION_TAP.equals(intent.getAction())) {
            return;
        }
        final String path = intent.getStringExtra(EXTRA_PATH);
        final Context appCtx = context.getApplicationContext();
        final PendingResult result = goAsync();
        EXECUTOR.execute(() -> {
            try {
                String baseUrl = getBaseUrl(appCtx);
                if (path != null && !path.isEmpty() && !"/refresh".equals(path)) {
                    httpGet(baseUrl + path, 4500);
                }
                WidgetSnapshot snap = fetchSnapshot(baseUrl);
                updateAllWidgets(appCtx, snap);
            } finally {
                result.finish();
            }
        });
    }

    public static void refreshAsync(Context context, Runnable onDone) {
        final Context appCtx = context.getApplicationContext();
        EXECUTOR.execute(() -> {
            WidgetSnapshot snap = fetchSnapshot(getBaseUrl(appCtx));
            updateAllWidgets(appCtx, snap);
            if (onDone != null) {
                onDone.run();
            }
        });
    }

    public static void updateAllWidgets(Context context, WidgetSnapshot snap) {
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        ComponentName provider = new ComponentName(context, MatrixWidgetProvider.class);
        int[] ids = manager.getAppWidgetIds(provider);
        if (ids == null || ids.length == 0) {
            return;
        }
        RemoteViews views = buildRemoteViews(context, snap);
        for (int id : ids) {
            manager.updateAppWidget(id, views);
        }
    }

    private static RemoteViews buildRemoteViews(Context context, WidgetSnapshot snap) {
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.widget_matrix);
        String baseUrl = getBaseUrl(context);

        // Status dot & subtitle
        views.setImageViewResource(R.id.status_dot, snap.online ? R.drawable.dot_online : R.drawable.dot_offline);
        views.setTextViewText(R.id.subtitle_text, snap.buildSubtitle());

        // Sleep / Wake pill
        if (snap.online && snap.sleeping) {
            views.setTextViewText(R.id.btn_sleep, "Wake");
            views.setInt(R.id.btn_sleep, "setBackgroundResource", R.drawable.pill_active_sleep);
            views.setTextColor(R.id.btn_sleep, Color.parseColor("#FCA5A5"));
        } else {
            views.setTextViewText(R.id.btn_sleep, "Off");
            views.setInt(R.id.btn_sleep, "setBackgroundResource", R.drawable.pill_idle);
            views.setTextColor(R.id.btn_sleep, Color.parseColor("#E4E4E7"));
        }

        // Brightness label
        if (snap.online) {
            String bText = snap.effectiveBrightness + "%" + (snap.nightDimActive ? " Night" : "");
            views.setTextViewText(R.id.label_brightness_val, bText);
        } else {
            views.setTextViewText(R.id.label_brightness_val, "--%");
        }

        // Mode pills
        setPillState(views, R.id.btn_mode_default, snap.online && "default".equals(snap.displayMode),
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_mode_lyrics, snap.online && "lyrics".equals(snap.displayMode),
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_mode_cd, snap.online && "cd".equals(snap.displayMode),
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_mode_clock, snap.online && "clock".equals(snap.displayMode),
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");

        // Brightness pills (20 / 40 / 65 / 90)
        setPillState(views, R.id.btn_b_20, snap.online && !snap.sleeping && snap.brightness == 20,
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_b_40, snap.online && !snap.sleeping && snap.brightness == 40,
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_b_65, snap.online && !snap.sleeping && snap.brightness == 65,
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_b_90, snap.online && !snap.sleeping && snap.brightness == 90,
                R.drawable.pill_active_default, "#67E8F9", "#E4E4E7");

        // Accent pills (Contrast / Album / Purple / Green)
        setPillState(views, R.id.btn_a_contrast, snap.online && "contrast".equals(snap.accentName),
                R.drawable.pill_active_contrast, "#67E8F9", "#E4E4E7");
        setPillState(views, R.id.btn_a_auto, snap.online && "auto".equals(snap.accentName),
                R.drawable.pill_active_album, "#FCD34D", "#E4E4E7");
        setPillState(views, R.id.btn_a_neon, snap.online && "neon".equals(snap.accentName),
                R.drawable.pill_active_purple, "#E9D5FF", "#D8B4FE");
        setPillState(views, R.id.btn_a_spotify, snap.online && "spotify".equals(snap.accentName),
                R.drawable.pill_active_green, "#86EFAC", "#86EFAC");

        // Wire PendingIntents (FLAG_IMMUTABLE required on Android 12+)
        bindTap(context, views, R.id.btn_sleep, 101, "/sleep?set=toggle");
        bindTap(context, views, R.id.btn_refresh, 102, "/refresh");

        Intent webIntent = new Intent(Intent.ACTION_VIEW, Uri.parse(baseUrl + "/"));
        webIntent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        PendingIntent webPi = PendingIntent.getActivity(
                context, 103, webIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.btn_open_web, webPi);

        // Header opens companion app
        Intent appIntent = new Intent(context, MainActivity.class);
        appIntent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent appPi = PendingIntent.getActivity(
                context, 104, appIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.title_text, appPi);

        bindTap(context, views, R.id.btn_mode_default, 201, "/mode?set=default");
        bindTap(context, views, R.id.btn_mode_lyrics, 202, "/mode?set=lyrics");
        bindTap(context, views, R.id.btn_mode_cd, 203, "/mode?set=cd");
        bindTap(context, views, R.id.btn_mode_clock, 204, "/mode?set=clock");

        bindTap(context, views, R.id.btn_b_20, 301, "/brightness?set=20");
        bindTap(context, views, R.id.btn_b_40, 302, "/brightness?set=40");
        bindTap(context, views, R.id.btn_b_65, 303, "/brightness?set=65");
        bindTap(context, views, R.id.btn_b_90, 304, "/brightness?set=90");

        bindTap(context, views, R.id.btn_a_contrast, 401, "/accent?set=contrast");
        bindTap(context, views, R.id.btn_a_auto, 402, "/accent?set=auto");
        bindTap(context, views, R.id.btn_a_neon, 403, "/accent?set=neon");
        bindTap(context, views, R.id.btn_a_spotify, 404, "/accent?set=spotify");

        return views;
    }

    private static void setPillState(
            RemoteViews views, int viewId, boolean active,
            int activeBg, String activeColorHex, String idleColorHex) {
        views.setInt(viewId, "setBackgroundResource", active ? activeBg : R.drawable.pill_idle);
        views.setTextColor(viewId, Color.parseColor(active ? activeColorHex : idleColorHex));
    }

    private static void bindTap(Context context, RemoteViews views, int viewId, int reqCode, String path) {
        Intent intent = new Intent(context, MatrixWidgetProvider.class);
        intent.setAction(ACTION_TAP);
        intent.putExtra(EXTRA_PATH, path);
        PendingIntent pi = PendingIntent.getBroadcast(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(viewId, pi);
    }

    public static WidgetSnapshot fetchSnapshot(String baseUrl) {
        String body = httpGet(baseUrl + "/api/widget", 4500);
        if (body == null) {
            return WidgetSnapshot.offline();
        }
        try {
            JSONObject obj = new JSONObject(body);
            WidgetSnapshot s = new WidgetSnapshot();
            s.online = true;
            s.displayMode = obj.optString("display_mode", "default");
            s.effectiveMode = obj.optString("effective_mode", "");
            s.brightness = obj.optInt("brightness", 65);
            s.effectiveBrightness = obj.optInt("effective_brightness", s.brightness);
            s.nightDimActive = obj.optBoolean("night_dim_active", false);
            s.sleeping = obj.optBoolean("sleeping", false);
            s.isPlaying = obj.optBoolean("is_playing", false);
            s.clockWeatherEnabled = obj.optBoolean("clock_weather_enabled", false);
            s.weatherTemp = obj.isNull("weather_temp") ? null : obj.optInt("weather_temp");
            s.weatherUnit = obj.optString("clock_weather_unit", "F");
            s.accentName = obj.optString("accent_name", "contrast");
            s.title = obj.optString("title", "");
            s.artist = obj.optString("artist", "");
            return s;
        } catch (Exception e) {
            return WidgetSnapshot.offline();
        }
    }

    private static String httpGet(String urlStr, int timeoutMs) {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(urlStr);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setUseCaches(false);
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                return null;
            }
            InputStream is = conn.getInputStream();
            BufferedReader br = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line);
            }
            br.close();
            return sb.toString();
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    public static class WidgetSnapshot {
        public boolean online = false;
        public String displayMode = "default";
        public String effectiveMode = "";
        public int brightness = 65;
        public int effectiveBrightness = 65;
        public boolean nightDimActive = false;
        public boolean sleeping = false;
        public boolean isPlaying = false;
        public boolean clockWeatherEnabled = false;
        public Integer weatherTemp = null;
        public String weatherUnit = "F";
        public String accentName = "contrast";
        public String title = "";
        public String artist = "";

        public static WidgetSnapshot offline() {
            return new WidgetSnapshot();
        }

        public String buildSubtitle() {
            if (!online) {
                return "Offline \u2014 check Tailscale";
            }
            if (sleeping) {
                return "Sleeping";
            }
            if (isPlaying && !title.isEmpty()) {
                return artist.isEmpty() ? title : title + " \u00b7 " + artist;
            }
            if (clockWeatherEnabled && weatherTemp != null) {
                return "Clock \u00b7 " + weatherTemp + "\u00b0" + weatherUnit;
            }
            return "Clock idle";
        }
    }
}
