package com.spotifymatrix.widget;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.BitmapShader;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.PorterDuff;
import android.graphics.PorterDuffXfermode;
import android.graphics.RadialGradient;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.Shader;
import android.widget.RemoteViews;

import org.json.JSONArray;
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

    private static final int DEFAULT_CONTRAST_RGB = Color.rgb(0, 220, 220);
    private static final int DEFAULT_ALBUM_RGB = Color.rgb(30, 215, 96);
    private static final int PURPLE_RGB = Color.rgb(180, 60, 255);
    private static final int GREEN_RGB = Color.rgb(30, 215, 96);
    private static final int NIGHT_INDIGO_RGB = Color.rgb(129, 140, 248);
    private static final int SLEEP_RED_RGB = Color.rgb(248, 113, 113);

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();

    // Small in-memory album art cache so button taps stay instant without re-downloading.
    private static String cachedArtUrl = null;
    private static Bitmap cachedArtBitmap = null;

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
        Bitmap art = (snap.online && snap.isPlaying) ? fetchAlbumArtCached(snap.imageUrl) : null;
        RemoteViews views = buildRemoteViews(context, snap, art);
        for (int id : ids) {
            manager.updateAppWidget(id, views);
        }
    }

    private static RemoteViews buildRemoteViews(Context context, WidgetSnapshot snap, Bitmap art) {
        RemoteViews views = new RemoteViews(context.getPackageName(), R.layout.widget_matrix);

        int contrastCol = snap.online ? snap.contrastRgb : DEFAULT_CONTRAST_RGB;
        int albumCol = snap.online ? snap.albumRgb : DEFAULT_ALBUM_RGB;
        int accentCol = snap.online ? snap.accentRgb : DEFAULT_CONTRAST_RGB;
        int contrastText = liftReadable(contrastCol);
        int albumText = liftReadable(albumCol);
        int accentText = liftReadable(accentCol);

        // Layer 0: Blurred album cover + dual Album/Contrast glow & gradient border
        views.setImageViewBitmap(
                R.id.bg_card,
                renderCardBackground(art, albumCol, contrastCol, snap.online, snap.sleeping)
        );

        // Hero thumbnail: crisp rounded album cover or glowing matrix vinyl emblem
        views.setImageViewBitmap(
                R.id.album_art,
                renderHeroThumbnail(art, albumCol, contrastCol, snap.isPlaying && art != null, snap.sleeping)
        );

        // Text hierarchy
        views.setTextViewText(R.id.title_text, snap.buildTitle());
        views.setTextViewText(R.id.subtitle_text, snap.buildSubtitle());
        views.setImageViewResource(R.id.status_dot, snap.online ? R.drawable.dot_online : R.drawable.dot_offline);
        views.setTextViewText(R.id.meta_text, snap.buildMeta());
        views.setTextColor(R.id.meta_text, snap.sleeping ? Color.parseColor("#FCA5A5") : accentText);

        // Night Dim toggle pill
        boolean nightOn = snap.online && snap.nightDimEnabled;
        if (nightOn) {
            views.setImageViewBitmap(R.id.bg_btn_night, renderPillBitmap(104, 38, NIGHT_INDIGO_RGB, true, null));
            views.setTextViewText(R.id.txt_btn_night, snap.nightDimActive ? "\u263E Night On" : "\u263E Night");
            views.setTextColor(R.id.txt_btn_night, Color.parseColor("#E0E7FF"));
        } else {
            views.setImageViewResource(R.id.bg_btn_night, R.drawable.pill_idle);
            views.setTextViewText(R.id.txt_btn_night, "\u263E Night");
            views.setTextColor(R.id.txt_btn_night, Color.parseColor("#D4D4D8"));
        }

        // Sleep / Power pill
        if (snap.online && snap.sleeping) {
            views.setImageViewBitmap(R.id.bg_btn_sleep, renderPillBitmap(120, 34, SLEEP_RED_RGB, true, null));
            views.setTextViewText(R.id.txt_btn_sleep, "Wake Up");
            views.setTextColor(R.id.txt_btn_sleep, Color.parseColor("#FEE2E2"));
        } else {
            views.setImageViewResource(R.id.bg_btn_sleep, R.drawable.pill_idle);
            views.setTextViewText(R.id.txt_btn_sleep, "Power Off");
            views.setTextColor(R.id.txt_btn_sleep, Color.parseColor("#D4D4D8"));
        }

        // Mode dock (active glows with live Contrast RGB)
        Bitmap activeDockPill = renderPillBitmap(112, 42, contrastCol, true, null);
        setDockPill(views, R.id.bg_mode_default, R.id.txt_mode_default,
                snap.online && "default".equals(snap.displayMode), activeDockPill, contrastText);
        setDockPill(views, R.id.bg_mode_lyrics, R.id.txt_mode_lyrics,
                snap.online && "lyrics".equals(snap.displayMode), activeDockPill, contrastText);
        setDockPill(views, R.id.bg_mode_cd, R.id.txt_mode_cd,
                snap.online && "cd".equals(snap.displayMode), activeDockPill, contrastText);
        setDockPill(views, R.id.bg_mode_clock, R.id.txt_mode_clock,
                snap.online && "clock".equals(snap.displayMode), activeDockPill, contrastText);

        // Brightness dock (20 / 40 / 65 / 90)
        setDockPill(views, R.id.bg_b_20, R.id.txt_b_20,
                snap.online && !snap.sleeping && snap.brightness == 20, activeDockPill, contrastText);
        setDockPill(views, R.id.bg_b_40, R.id.txt_b_40,
                snap.online && !snap.sleeping && snap.brightness == 40, activeDockPill, contrastText);
        setDockPill(views, R.id.bg_b_65, R.id.txt_b_65,
                snap.online && !snap.sleeping && snap.brightness == 65, activeDockPill, contrastText);
        setDockPill(views, R.id.bg_b_90, R.id.txt_b_90,
                snap.online && !snap.sleeping && snap.brightness == 90, activeDockPill, contrastText);

        // Accent swatch chips with LIVE color indicator dots
        setSwatchPill(views, R.id.bg_a_contrast, R.id.txt_a_contrast,
                contrastCol, snap.online && "contrast".equals(snap.accentName), contrastText, "#E4E4E7");
        setSwatchPill(views, R.id.bg_a_auto, R.id.txt_a_auto,
                albumCol, snap.online && "auto".equals(snap.accentName), albumText, "#E4E4E7");
        setSwatchPill(views, R.id.bg_a_neon, R.id.txt_a_neon,
                PURPLE_RGB, snap.online && "neon".equals(snap.accentName), Color.parseColor("#F3E8FF"), "#D8B4FE");
        setSwatchPill(views, R.id.bg_a_spotify, R.id.txt_a_spotify,
                GREEN_RGB, snap.online && "spotify".equals(snap.accentName), Color.parseColor("#DCFCE7"), "#86EFAC");

        // Tapping widget background, album art, or title opens MainActivity (embedded full webpage!)
        Intent appIntent = new Intent(context, MainActivity.class);
        appIntent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent appPi = PendingIntent.getActivity(
                context, 100, appIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.widget_root, appPi);
        views.setOnClickPendingIntent(R.id.album_art, appPi);
        views.setOnClickPendingIntent(R.id.hero_text, appPi);

        // Button actions (FLAG_IMMUTABLE required on Android 12+)
        bindTap(context, views, R.id.btn_night, 101, "/night-dim?set=toggle");
        bindTap(context, views, R.id.btn_sleep, 102, "/sleep?set=toggle");
        bindTap(context, views, R.id.btn_refresh, 103, "/refresh");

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

    private static void setDockPill(
            RemoteViews views, int bgId, int txtId, boolean active, Bitmap activeBmp, int activeTextColor) {
        if (active) {
            views.setImageViewBitmap(bgId, activeBmp);
            views.setTextColor(txtId, activeTextColor);
        } else {
            views.setImageViewBitmap(bgId, null);
            views.setTextColor(txtId, Color.parseColor("#D4D4D8"));
        }
    }

    private static void setSwatchPill(
            RemoteViews views, int bgId, int txtId, int swatchColor,
            boolean active, int activeTextColor, String idleTextHex) {
        views.setImageViewBitmap(bgId, renderPillBitmap(112, 42, swatchColor, active, swatchColor));
        views.setTextColor(txtId, active ? activeTextColor : Color.parseColor(idleTextHex));
    }

    private static void bindTap(Context context, RemoteViews views, int viewId, int reqCode, String path) {
        Intent intent = new Intent(context, MatrixWidgetProvider.class);
        intent.setAction(ACTION_TAP);
        intent.putExtra(EXTRA_PATH, path);
        PendingIntent pi = PendingIntent.getBroadcast(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(viewId, pi);
    }

    // ── Canvas Rendering Helpers (compact sizes for fast Binder IPC) ──

    private static Bitmap renderCardBackground(
            Bitmap art, int albumColor, int contrastColor, boolean online, boolean sleeping) {
        final int w = 340;
        final int h = 220;
        final float r = 24f;

        Bitmap out = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        RectF rect = new RectF(0, 0, w, h);

        // Clip rounded card mask
        Bitmap content = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas cc = new Canvas(content);

        // Base dark surface
        Paint basePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        basePaint.setShader(new LinearGradient(
                0, 0, w, h,
                Color.rgb(18, 18, 24), Color.rgb(9, 9, 12), Shader.TileMode.CLAMP));
        cc.drawRect(rect, basePaint);

        // Blurred album cover backdrop when playing
        if (art != null && !sleeping) {
            Bitmap tiny = Bitmap.createScaledBitmap(art, 22, 16, true);
            Bitmap blurred = Bitmap.createScaledBitmap(tiny, w, h, true);
            Paint artPaint = new Paint(Paint.FILTER_BITMAP_FLAG);
            artPaint.setAlpha(155);
            cc.drawBitmap(blurred, 0, 0, artPaint);
            tiny.recycle();
            blurred.recycle();
        }

        // Dual atmospheric glow: Album RGB (top-left) + Contrast RGB (bottom-right)
        int topAlpha = sleeping ? 40 : (art != null ? 95 : 80);
        int botAlpha = sleeping ? 35 : (art != null ? 105 : 95);
        Paint glow1 = new Paint(Paint.ANTI_ALIAS_FLAG);
        glow1.setShader(new RadialGradient(
                w * 0.16f, h * 0.18f, w * 0.72f,
                withAlpha(albumColor, topAlpha), Color.TRANSPARENT, Shader.TileMode.CLAMP));
        cc.drawRect(rect, glow1);

        Paint glow2 = new Paint(Paint.ANTI_ALIAS_FLAG);
        glow2.setShader(new RadialGradient(
                w * 0.88f, h * 0.88f, w * 0.78f,
                withAlpha(contrastColor, botAlpha), Color.TRANSPARENT, Shader.TileMode.CLAMP));
        cc.drawRect(rect, glow2);

        // Moody legibility scrim so text & pills always pop
        Paint scrim = new Paint(Paint.ANTI_ALIAS_FLAG);
        scrim.setShader(new LinearGradient(
                0, 0, 0, h,
                Color.argb(art != null ? 115 : 80, 8, 8, 12),
                Color.argb(art != null ? 190 : 155, 7, 7, 10),
                Shader.TileMode.CLAMP));
        cc.drawRect(rect, scrim);

        // Round-rect clip via SRC_IN
        Paint maskPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        maskPaint.setColor(Color.WHITE);
        canvas.drawRoundRect(rect, r, r, maskPaint);
        maskPaint.setXfermode(new PorterDuffXfermode(PorterDuff.Mode.SRC_IN));
        canvas.drawBitmap(content, 0, 0, maskPaint);
        content.recycle();

        // Crisp dual-color gradient border (Contrast RGB -> Album RGB)
        Paint border = new Paint(Paint.ANTI_ALIAS_FLAG);
        border.setStyle(Paint.Style.STROKE);
        border.setStrokeWidth(2.6f);
        int b1 = online ? withAlpha(contrastColor, sleeping ? 110 : 210) : Color.argb(120, 90, 90, 105);
        int b2 = online ? withAlpha(albumColor, sleeping ? 90 : 210) : Color.argb(110, 70, 70, 85);
        border.setShader(new LinearGradient(0, 0, w, h, b1, b2, Shader.TileMode.CLAMP));
        RectF inset = new RectF(1.4f, 1.4f, w - 1.4f, h - 1.4f);
        canvas.drawRoundRect(inset, r - 1f, r - 1f, border);

        return out;
    }

    private static Bitmap renderHeroThumbnail(
            Bitmap art, int albumColor, int contrastColor, boolean showArt, boolean sleeping) {
        final int size = 96;
        final float r = 18f;
        Bitmap out = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        RectF rect = new RectF(0, 0, size, size);

        if (showArt && art != null) {
            Bitmap scaled = Bitmap.createScaledBitmap(art, size, size, true);
            Paint p = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);
            p.setShader(new BitmapShader(scaled, Shader.TileMode.CLAMP, Shader.TileMode.CLAMP));
            canvas.drawRoundRect(rect, r, r, p);
            scaled.recycle();
        } else {
            // Sleek glowing vinyl/matrix emblem when idle or sleeping
            Paint bg = new Paint(Paint.ANTI_ALIAS_FLAG);
            bg.setShader(new LinearGradient(
                    0, 0, size, size,
                    withAlpha(albumColor, sleeping ? 55 : 95),
                    Color.rgb(15, 16, 22), Shader.TileMode.CLAMP));
            canvas.drawRoundRect(rect, r, r, bg);

            float cx = size / 2f;
            float cy = size / 2f;
            Paint disc = new Paint(Paint.ANTI_ALIAS_FLAG);
            disc.setColor(Color.rgb(20, 22, 28));
            canvas.drawCircle(cx, cy, 30f, disc);

            Paint ring = new Paint(Paint.ANTI_ALIAS_FLAG);
            ring.setStyle(Paint.Style.STROKE);
            ring.setStrokeWidth(4.5f);
            ring.setShader(new LinearGradient(
                    cx - 30, cy - 30, cx + 30, cy + 30,
                    withAlpha(contrastColor, sleeping ? 120 : 255),
                    withAlpha(albumColor, sleeping ? 100 : 255),
                    Shader.TileMode.CLAMP));
            canvas.drawCircle(cx, cy, 29f, ring);

            Paint groove = new Paint(Paint.ANTI_ALIAS_FLAG);
            groove.setStyle(Paint.Style.STROKE);
            groove.setStrokeWidth(1.8f);
            groove.setColor(Color.argb(90, 255, 255, 255));
            canvas.drawCircle(cx, cy, 19f, groove);

            Paint label = new Paint(Paint.ANTI_ALIAS_FLAG);
            label.setColor(withAlpha(contrastColor, sleeping ? 120 : 240));
            canvas.drawCircle(cx, cy, 10f, label);

            Paint hole = new Paint(Paint.ANTI_ALIAS_FLAG);
            hole.setColor(Color.rgb(12, 12, 16));
            canvas.drawCircle(cx, cy, 4f, hole);
        }

        // Subtle luminous rim
        Paint rim = new Paint(Paint.ANTI_ALIAS_FLAG);
        rim.setStyle(Paint.Style.STROKE);
        rim.setStrokeWidth(2.4f);
        rim.setShader(new LinearGradient(
                0, 0, size, size,
                withAlpha(contrastColor, sleeping ? 100 : 210),
                withAlpha(albumColor, sleeping ? 80 : 185),
                Shader.TileMode.CLAMP));
        canvas.drawRoundRect(new RectF(1.2f, 1.2f, size - 1.2f, size - 1.2f), r - 1f, r - 1f, rim);

        return out;
    }

    private static Bitmap renderPillBitmap(int w, int h, int tintColor, boolean active, Integer dotColor) {
        Bitmap out = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        float r = h * 0.44f;
        RectF inset = new RectF(1.2f, 1.2f, w - 1.2f, h - 1.2f);

        Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG);
        fill.setColor(active ? withAlpha(tintColor, 82) : Color.argb(56, 0, 0, 0));
        canvas.drawRoundRect(inset, r, r, fill);

        Paint stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
        stroke.setStyle(Paint.Style.STROKE);
        stroke.setStrokeWidth(active ? 2.2f : 1.3f);
        stroke.setColor(active ? withAlpha(tintColor, 235) : Color.argb(58, 255, 255, 255));
        canvas.drawRoundRect(inset, r, r, stroke);

        if (dotColor != null) {
            float dotR = active ? 6.2f : 5.4f;
            float dx = 14f;
            float dy = h / 2f;
            Paint dot = new Paint(Paint.ANTI_ALIAS_FLAG);
            dot.setColor(dotColor | 0xFF000000);
            canvas.drawCircle(dx, dy, dotR, dot);
            if (active) {
                Paint halo = new Paint(Paint.ANTI_ALIAS_FLAG);
                halo.setStyle(Paint.Style.STROKE);
                halo.setStrokeWidth(1.5f);
                halo.setColor(Color.argb(210, 255, 255, 255));
                canvas.drawCircle(dx, dy, dotR + 1.2f, halo);
            }
        }
        return out;
    }

    private static int withAlpha(int rgb, int alpha) {
        return Color.argb(alpha, Color.red(rgb), Color.green(rgb), Color.blue(rgb));
    }

    private static int liftReadable(int rgb) {
        int r = Color.red(rgb);
        int g = Color.green(rgb);
        int b = Color.blue(rgb);
        double lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
        double blend = lum < 145 ? Math.min(0.62, (165 - lum) / 165.0) : 0.25;
        return Color.rgb(
                (int) Math.min(255, r + (255 - r) * blend),
                (int) Math.min(255, g + (255 - g) * blend),
                (int) Math.min(255, b + (255 - b) * blend)
        );
    }

    private static int parseRgb(JSONArray arr, int fallback) {
        if (arr == null || arr.length() < 3) {
            return fallback;
        }
        return Color.rgb(
                Math.max(0, Math.min(255, arr.optInt(0, Color.red(fallback)))),
                Math.max(0, Math.min(255, arr.optInt(1, Color.green(fallback)))),
                Math.max(0, Math.min(255, arr.optInt(2, Color.blue(fallback))))
        );
    }

    private static synchronized Bitmap fetchAlbumArtCached(String imageUrl) {
        if (imageUrl == null || imageUrl.trim().isEmpty()) {
            return null;
        }
        String clean = imageUrl.trim();
        if (clean.equals(cachedArtUrl) && cachedArtBitmap != null && !cachedArtBitmap.isRecycled()) {
            return cachedArtBitmap;
        }
        HttpURLConnection conn = null;
        try {
            URL url = new URL(clean);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(4000);
            conn.setReadTimeout(4000);
            if (conn.getResponseCode() < 200 || conn.getResponseCode() >= 300) {
                return null;
            }
            InputStream is = conn.getInputStream();
            Bitmap raw = BitmapFactory.decodeStream(is);
            is.close();
            if (raw == null) {
                return null;
            }
            Bitmap small = Bitmap.createScaledBitmap(raw, 160, 160, true);
            if (small != raw) {
                raw.recycle();
            }
            cachedArtUrl = clean;
            cachedArtBitmap = small;
            return small;
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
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
            s.nightDimEnabled = obj.optBoolean("night_dim_enabled", false);
            s.nightDimActive = obj.optBoolean("night_dim_active", false);
            s.sleeping = obj.optBoolean("sleeping", false);
            s.isPlaying = obj.optBoolean("is_playing", false);
            s.clockWeatherEnabled = obj.optBoolean("clock_weather_enabled", false);
            s.weatherTemp = obj.isNull("weather_temp") ? null : obj.optInt("weather_temp");
            s.weatherUnit = obj.optString("clock_weather_unit", "F");
            s.accentName = obj.optString("accent_name", "contrast");
            s.accentRgb = parseRgb(obj.optJSONArray("accent_rgb"), DEFAULT_CONTRAST_RGB);
            s.contrastRgb = parseRgb(obj.optJSONArray("contrast_accent_rgb"), DEFAULT_CONTRAST_RGB);
            s.albumRgb = parseRgb(obj.optJSONArray("album_accent_rgb"), DEFAULT_ALBUM_RGB);
            s.imageUrl = obj.isNull("image_url") ? "" : obj.optString("image_url", "");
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
        public boolean nightDimEnabled = false;
        public boolean nightDimActive = false;
        public boolean sleeping = false;
        public boolean isPlaying = false;
        public boolean clockWeatherEnabled = false;
        public Integer weatherTemp = null;
        public String weatherUnit = "F";
        public String accentName = "contrast";
        public int accentRgb = DEFAULT_CONTRAST_RGB;
        public int contrastRgb = DEFAULT_CONTRAST_RGB;
        public int albumRgb = DEFAULT_ALBUM_RGB;
        public String imageUrl = "";
        public String title = "";
        public String artist = "";

        public static WidgetSnapshot offline() {
            return new WidgetSnapshot();
        }

        public String buildTitle() {
            if (!online) {
                return "SpotifyMatrix";
            }
            if (sleeping) {
                return "Sleeping";
            }
            if (isPlaying && !title.isEmpty()) {
                return title;
            }
            if (clockWeatherEnabled && weatherTemp != null) {
                return "Clock \u00b7 " + weatherTemp + "\u00b0" + weatherUnit;
            }
            return "SpotifyMatrix";
        }

        public String buildSubtitle() {
            if (!online) {
                return "Tap to open control panel";
            }
            if (sleeping) {
                return "Tap Wake or open panel";
            }
            if (isPlaying) {
                return artist.isEmpty() ? "Playing on Spotify" : artist;
            }
            return "Clock idle \u00b7 tap to open panel";
        }

        public String buildMeta() {
            if (!online) {
                return "Offline \u00b7 check Tailscale";
            }
            if (sleeping) {
                return "Display off";
            }
            String accentLabel;
            if ("auto".equals(accentName)) {
                accentLabel = "Album";
            } else if ("neon".equals(accentName)) {
                accentLabel = "Purple";
            } else if ("spotify".equals(accentName)) {
                accentLabel = "Green";
            } else if ("contrast".equals(accentName)) {
                accentLabel = "Contrast";
            } else {
                accentLabel = accentName;
            }
            return effectiveBrightness + "%" + (nightDimActive ? " Night" : "") + " \u00b7 " + accentLabel;
        }
    }
}
