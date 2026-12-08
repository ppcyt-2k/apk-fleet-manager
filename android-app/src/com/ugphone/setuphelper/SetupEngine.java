package com.ugphone.setuphelper;

import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.Date;
import java.util.Enumeration;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

public class SetupEngine {
    private static SetupEngine instance;

    private static final String PREFS_NAME = "htsu_prefs";
    private static final String KEY_REPO = "github_repo";
    private static final String KEY_TAG = "release_tag";
    private static final String KEY_USE_SU = "use_su";
    private static final String KEY_VERIFY_SHA = "verify_sha256";
    private static final String KEY_ACTIVE_BRANCH = "active_branch";
    private static final String KEY_LAST_REV = "last_sync_revision";

    private static final String DEFAULT_REPO = "ppcyt-2k/apk-fleet-manager";
    private static final String DEFAULT_TAG = "base-release";

    private static final Pattern BRANCH_RE = Pattern.compile("^[A-Za-z0-9._-]+$");
    private static final Pattern REPO_RE = Pattern.compile("^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$");
    private static final Pattern TAG_RE = Pattern.compile("^[A-Za-z0-9._-]+$");
    private static final Pattern PKG_RE = Pattern.compile("^[a-zA-Z0-9._]+$");
    private static final int MAX_LOGS = 200;

    private final Context context;
    private final SharedPreferences prefs;
    private final File cacheRoot;
    private final File branchesCacheFile;
    private final Object lock = new Object();
    private final Object pkgCacheLock = new Object();

    private volatile boolean hasRoot = false;
    private volatile String suBinary = "su";
    private volatile boolean useSuZero = false;
    private boolean working = false;
    private int progress = 0;
    private String statusMsg = "SẴN SÀNG";
    private String lastError = "";
    private final List<String> logs = new ArrayList<>();

    public static synchronized SetupEngine getInstance(Context ctx) {
        if (instance == null) {
            instance = new SetupEngine(ctx.getApplicationContext());
        }
        return instance;
    }

    private SetupEngine(Context ctx) {
        this.context = ctx;
        this.prefs = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        this.cacheRoot = new File(ctx.getFilesDir(), "cache");
        this.branchesCacheFile = new File(ctx.getFilesDir(), "branches.data");
        if (!cacheRoot.exists()) {
            cacheRoot.mkdirs();
        }
        addLog("Hỗ Trợ Setup Ugphone đã khởi động.");
        new Thread(new Runnable() {
            @Override
            public void run() {
                hasRoot = detectRoot();
                addLog(hasRoot ? "Đã phát hiện quyền Root (su sẵn sàng)." : "Chạy chế độ Không Root (PackageInstaller).");
            }
        }).start();
    }

    private String findSuBinary() {
        String[] candidates = {
            "/system/xbin/su",
            "/system/bin/su",
            "/sbin/su",
            "/su/bin/su",
            "/vendor/bin/su"
        };
        for (String p : candidates) {
            File f = new File(p);
            if (f.exists() && f.canExecute()) {
                return p;
            }
        }
        return "su";
    }

    private boolean detectRoot() {
        String bin = findSuBinary();
        suBinary = bin;
        try {
            CmdResult res = execCmd(new String[]{bin, "-c", "id"}, 15000);
            if (res.exitCode == 0 && res.stdout.contains("uid=0")) {
                useSuZero = false;
                return true;
            }
        } catch (Exception ignored) {
        }
        try {
            CmdResult res = execCmd(new String[]{bin, "0", "/system/bin/sh", "-c", "id"}, 15000);
            if (res.exitCode == 0 && res.stdout.contains("uid=0")) {
                useSuZero = true;
                return true;
            }
        } catch (Exception ignored) {
        }
        return false;
    }

    private CmdResult execSu(String shellCmd, long timeoutMs) throws Exception {
        String bin = suBinary != null ? suBinary : "su";
        if (useSuZero) {
            return execCmd(new String[]{bin, "0", "/system/bin/sh", "-c", shellCmd}, timeoutMs);
        }
        return execCmd(new String[]{bin, "-c", shellCmd}, timeoutMs);
    }

    public void addLog(String msg) {
        String time = new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date());
        String line = "[" + time + "] " + msg;
        synchronized (lock) {
            logs.add(line);
            while (logs.size() > MAX_LOGS) {
                logs.remove(0);
            }
        }
    }

    private void setProgress(boolean isWorking, int pct, String msg) {
        synchronized (lock) {
            this.working = isWorking;
            this.progress = Math.max(0, Math.min(100, pct));
            this.statusMsg = msg;
        }
    }

    private String getRepo() {
        return prefs.getString(KEY_REPO, DEFAULT_REPO).trim();
    }

    private String getTag() {
        return prefs.getString(KEY_TAG, DEFAULT_TAG).trim();
    }

    private boolean getUseSu() {
        return prefs.getBoolean(KEY_USE_SU, true);
    }

    private boolean getVerifySha() {
        return prefs.getBoolean(KEY_VERIFY_SHA, true);
    }

    private String getActiveBranch() {
        return prefs.getString(KEY_ACTIVE_BRANCH, "").trim();
    }

    public String getStatusJson() throws Exception {
        JSONObject obj = new JSONObject();
        synchronized (lock) {
            obj.put("working", working);
            obj.put("progress", progress);
            obj.put("status", statusMsg);
            obj.put("branch", getActiveBranch());
            obj.put("root", hasRoot);
            obj.put("mode", hasRoot ? "ROOT READY" : "NO-ROOT");
            obj.put("last_error", lastError != null ? lastError : "");
        }
        return obj.toString();
    }

    public String getConfigJson() throws Exception {
        JSONObject obj = new JSONObject();
        obj.put("github_repo", getRepo());
        obj.put("release_tag", getTag());
        obj.put("use_su", getUseSu());
        obj.put("verify_sha256", getVerifySha());
        return obj.toString();
    }

    public synchronized String updateConfig(String jsonBody) throws Exception {
        JSONObject req = new JSONObject(jsonBody);
        String repo = req.optString("github_repo", getRepo()).trim();
        String tag = req.optString("release_tag", getTag()).trim();
        if (!REPO_RE.matcher(repo).matches()) {
            throw new IllegalArgumentException("Định dạng github_repo không hợp lệ (ví dụ: user/repo).");
        }
        if (!TAG_RE.matcher(tag).matches()) {
            throw new IllegalArgumentException("Định dạng release_tag không hợp lệ.");
        }
        SharedPreferences.Editor ed = prefs.edit();
        ed.putString(KEY_REPO, repo);
        ed.putString(KEY_TAG, tag);
        if (req.has("use_su")) {
            ed.putBoolean(KEY_USE_SU, req.getBoolean("use_su"));
        }
        if (req.has("verify_sha256")) {
            ed.putBoolean(KEY_VERIFY_SHA, req.getBoolean("verify_sha256"));
        }
        ed.apply();
        addLog("Đã cập nhật cấu hình: " + repo + " (" + tag + ")");
        return "{\"ok\":true}";
    }

    public String getBranchesJson() throws Exception {
        List<String[]> branches = fetchBranches();
        String active = getActiveBranch();
        if (active.isEmpty() && !branches.isEmpty()) {
            active = branches.get(0)[0];
        }
        JSONObject out = new JSONObject();
        JSONArray arr = new JSONArray();
        for (String[] b : branches) {
            JSONObject item = new JSONObject();
            item.put("id", b[0]);
            item.put("label", b[1]);
            arr.put(item);
        }
        out.put("branches", arr);
        out.put("active", active);
        return out.toString();
    }

    private List<String[]> fetchBranches() {
        String repo = getRepo();
        if (REPO_RE.matcher(repo).matches()) {
            String url = "https://raw.githubusercontent.com/" + repo + "/main/branches.data";
            try {
                String text = httpGetText(url, 5000);
                List<String[]> parsed = parseBranchesText(text);
                if (!parsed.isEmpty()) {
                    writeTextFile(branchesCacheFile, text);
                    return parsed;
                }
            } catch (Exception ignored) {
            }
        }
        if (branchesCacheFile.exists()) {
            try {
                return parseBranchesText(readTextFile(branchesCacheFile));
            } catch (Exception ignored) {
            }
        }
        return new ArrayList<>();
    }

    private List<String[]> parseBranchesText(String text) {
        List<String[]> list = new ArrayList<>();
        Set<String> seen = new HashSet<>();
        for (String raw : text.split("\\r?\\n")) {
            String line = raw.trim();
            if (line.isEmpty() || line.startsWith("#")) continue;
            String id;
            String label;
            int eq = line.indexOf('=');
            if (eq >= 0) {
                id = line.substring(0, eq).trim();
                label = line.substring(eq + 1).trim();
                if (label.isEmpty()) label = id;
            } else {
                id = line;
                label = line;
            }
            if (BRANCH_RE.matcher(id).matches() && seen.add(id)) {
                list.add(new String[]{id, label});
            }
        }
        return list;
    }

    private static class ApkSlotInfo {
        int id;
        String fileName;
        String pkg;
        String apkVersionName;
        long apkVersionCode;
        boolean installed;
        String installedVersionName;
        long installedVersionCode;
        boolean needsUpdate;
        boolean downloaded;
        long expectedSize;
        String expectedSha256;
    }

    private List<ApkSlotInfo> buildSlotList() {
        List<ApkSlotInfo> slots = new ArrayList<>();
        String branch = getActiveBranch();
        if (branch.isEmpty() || !BRANCH_RE.matcher(branch).matches()) {
            return slots;
        }
        File branchDir = new File(cacheRoot, branch);
        if (!branchDir.isDirectory()) {
            return slots;
        }

        LinkedHashMap<Integer, String> orderedFiles = new LinkedHashMap<>();
        Map<Integer, Long> expectedSizes = new HashMap<>();
        Map<Integer, String> expectedShas = new HashMap<>();

        File manifestFile = new File(branchDir, "manifest.json");
        if (manifestFile.isFile()) {
            try {
                JSONObject manifest = new JSONObject(readTextFile(manifestFile));
                JSONArray arr = manifest.optJSONArray("slots");
                if (arr != null) {
                    for (int i = 0; i < arr.length(); i++) {
                        JSONObject s = arr.getJSONObject(i);
                        int sid = s.getInt("id");
                        String fname = s.getString("file");
                        orderedFiles.put(sid, fname);
                        if (s.has("size")) {
                            expectedSizes.put(sid, s.optLong("size", 0L));
                        }
                        if (s.has("sha256")) {
                            expectedShas.put(sid, s.optString("sha256", ""));
                        }
                    }
                }
            } catch (Exception ignored) {
            }
        }

        if (orderedFiles.isEmpty()) {
            File[] found = branchDir.listFiles();
            List<String> apkNames = new ArrayList<>();
            if (found != null) {
                for (File f : found) {
                    if (f.isFile() && f.getName().toLowerCase(Locale.US).endsWith(".apk")) {
                        apkNames.add(f.getName());
                    }
                }
            }
            Collections.sort(apkNames, new Comparator<String>() {
                @Override
                public int compare(String a, String b) {
                    return naturalCompare(a, b);
                }
            });
            for (int i = 0; i < apkNames.size(); i++) {
                orderedFiles.put(i + 1, apkNames.get(i));
            }
        }

        JSONObject pkgCache = loadPkgCache(branchDir);
        boolean pkgCacheDirty = false;
        Set<String> pmRootPkgs = null;
        PackageManager pm = context.getPackageManager();

        for (Map.Entry<Integer, String> entry : orderedFiles.entrySet()) {
            ApkSlotInfo info = new ApkSlotInfo();
            info.id = entry.getKey();
            info.fileName = entry.getValue();
            info.expectedSize = expectedSizes.containsKey(info.id) ? expectedSizes.get(info.id) : 0L;
            info.expectedSha256 = expectedShas.containsKey(info.id) ? expectedShas.get(info.id) : "";

            File apkFile = new File(branchDir, info.fileName);
            info.downloaded = apkFile.isFile() && (info.expectedSize <= 0 || apkFile.length() == info.expectedSize);

            if (info.downloaded) {
                PackageInfo archiveInfo = null;
                try {
                    archiveInfo = pm.getPackageArchiveInfo(apkFile.getAbsolutePath(), 0);
                } catch (Exception ignored) {
                }

                if (archiveInfo != null && archiveInfo.packageName != null) {
                    info.pkg = archiveInfo.packageName;
                    info.apkVersionName = archiveInfo.versionName != null ? archiveInfo.versionName : "";
                    info.apkVersionCode = getVersionCodeCompat(archiveInfo);

                    JSONObject cached = pkgCache.optJSONObject(info.fileName);
                    if (cached == null || !info.pkg.equals(cached.optString("pkg", ""))
                            || info.apkVersionCode != cached.optLong("versionCode", -1L)) {
                        try {
                            JSONObject meta = new JSONObject();
                            meta.put("pkg", info.pkg);
                            meta.put("versionName", info.apkVersionName);
                            meta.put("versionCode", info.apkVersionCode);
                            pkgCache.put(info.fileName, meta);
                            pkgCacheDirty = true;
                        } catch (Exception ignored) {
                        }
                    }
                } else {
                    info.pkg = "slot." + info.id + ".unknown";
                    info.apkVersionName = "";
                    info.apkVersionCode = 0;
                }
            } else {
                JSONObject cached = pkgCache.optJSONObject(info.fileName);
                if (cached != null && !cached.optString("pkg", "").isEmpty()) {
                    info.pkg = cached.optString("pkg");
                    info.apkVersionName = cached.optString("versionName", "");
                    info.apkVersionCode = cached.optLong("versionCode", 0L);
                } else {
                    info.pkg = "chua-tai." + info.fileName;
                    info.apkVersionName = "";
                    info.apkVersionCode = 0;
                }
            }

            if (PKG_RE.matcher(info.pkg).matches()
                    && !info.pkg.endsWith(".unknown")
                    && !info.pkg.startsWith("chua-tai.")) {
                try {
                    PackageInfo inst = pm.getPackageInfo(info.pkg, 0);
                    info.installed = true;
                    info.installedVersionName = inst.versionName != null ? inst.versionName : "";
                    info.installedVersionCode = getVersionCodeCompat(inst);
                } catch (PackageManager.NameNotFoundException e) {
                    if (hasRoot && getUseSu()) {
                        if (pmRootPkgs == null) {
                            pmRootPkgs = listRootPackages();
                        }
                        if (pmRootPkgs.contains(info.pkg)) {
                            info.installed = true;
                            info.installedVersionName = "?";
                            info.installedVersionCode = 0;
                        }
                    }
                }
            }

            info.needsUpdate = info.installed
                    && info.apkVersionCode > 0
                    && info.installedVersionCode > 0
                    && info.apkVersionCode != info.installedVersionCode;

            slots.add(info);
        }

        if (pkgCacheDirty) {
            savePkgCache(branchDir, pkgCache);
        }
        return slots;
    }

    private JSONObject loadPkgCache(File branchDir) {
        synchronized (pkgCacheLock) {
            File f = new File(branchDir, "pkg_cache.json");
            if (f.isFile()) {
                try {
                    return new JSONObject(readTextFile(f));
                } catch (Exception ignored) {
                }
            }
            return new JSONObject();
        }
    }

    private void savePkgCache(File branchDir, JSONObject pkgCache) {
        synchronized (pkgCacheLock) {
            try {
                writeTextFile(new File(branchDir, "pkg_cache.json"), pkgCache.toString());
            } catch (Exception ignored) {
            }
        }
    }

    private void inspectAndCacheApkPackage(File branchDir, File apkFile) {
        try {
            PackageInfo archiveInfo = context.getPackageManager().getPackageArchiveInfo(apkFile.getAbsolutePath(), 0);
            if (archiveInfo != null && archiveInfo.packageName != null) {
                synchronized (pkgCacheLock) {
                    JSONObject pkgCache = loadPkgCache(branchDir);
                    JSONObject meta = new JSONObject();
                    meta.put("pkg", archiveInfo.packageName);
                    meta.put("versionName", archiveInfo.versionName != null ? archiveInfo.versionName : "");
                    meta.put("versionCode", getVersionCodeCompat(archiveInfo));
                    pkgCache.put(apkFile.getName(), meta);
                    savePkgCache(branchDir, pkgCache);
                }
            }
        } catch (Exception ignored) {
        }
    }

    @SuppressWarnings("deprecation")
    private long getVersionCodeCompat(PackageInfo pi) {
        if (Build.VERSION.SDK_INT >= 28) {
            return pi.getLongVersionCode();
        }
        return pi.versionCode;
    }

    private Set<String> listRootPackages() {
        Set<String> set = new HashSet<>();
        try {
            CmdResult res = execSu("pm list packages", 15000);
            if (res.exitCode == 0) {
                for (String line : res.stdout.split("\\r?\\n")) {
                    String t = line.trim();
                    if (t.startsWith("package:")) {
                        set.add(t.substring("package:".length()).trim());
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return set;
    }

    public String getClonesJson() throws Exception {
        JSONArray arr = new JSONArray();
        for (ApkSlotInfo s : buildSlotList()) {
            JSONObject obj = new JSONObject();
            obj.put("id", s.id);
            obj.put("pkg", s.pkg);
            obj.put("apk", s.fileName);
            obj.put("installed", s.installed);
            obj.put("apk_version", s.apkVersionName);
            obj.put("installed_version", s.installedVersionName != null ? s.installedVersionName : "");
            obj.put("needs_update", s.needsUpdate);
            obj.put("downloaded", s.downloaded);
            arr.put(obj);
        }
        return arr.toString();
    }

    public boolean startAction(final String type, final String value) {
        return startAction(type, value, 0, 0, 0);
    }

    public boolean startAction(final String type, final String value, final int autoInstallQty) {
        return startAction(type, value, autoInstallQty, 0, 0);
    }

    public boolean startAction(
            final String type,
            final String value,
            final int autoInstallQty,
            final int fromSlot,
            final int toSlot) {
        synchronized (lock) {
            if (working) {
                return false;
            }
            working = true;
            progress = 5;
            statusMsg = "BẮT ĐẦU: " + type.toUpperCase(Locale.US);
            lastError = "";
        }
        new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    if ("switch".equals(type)) {
                        actionSwitch(value);
                        if (fromSlot > 0 && toSlot > 0) {
                            actionInstallRange(fromSlot, toSlot, value);
                        } else if (autoInstallQty > 0) {
                            int installedCount = 0;
                            for (ApkSlotInfo s : buildSlotList()) {
                                if (s.installed) installedCount++;
                            }
                            if (installedCount > 0) {
                                actionUpdateAll();
                                if (installedCount < autoInstallQty) {
                                    actionInstallMore(autoInstallQty - installedCount);
                                }
                            } else {
                                actionInstallMore(autoInstallQty);
                            }
                        }
                    } else if ("install_one".equals(type)) {
                        actionInstallOne(Integer.parseInt(value));
                    } else if ("install_range".equals(type)) {
                        actionInstallRange(fromSlot, toSlot, value);
                    } else if ("install_more".equals(type)) {
                        actionInstallMore(Integer.parseInt(value));
                    } else if ("update_all".equals(type)) {
                        actionUpdateAll();
                    } else if ("clear_data".equals(type)) {
                        actionClearData(Integer.parseInt(value));
                    } else if ("uninstall_one".equals(type)) {
                        actionUninstallOne(Integer.parseInt(value));
                    } else if ("sync_desired".equals(type)) {
                        actionSyncDesired();
                    } else {
                        throw new IllegalArgumentException("Lệnh không hợp lệ: " + type);
                    }
                } catch (Exception e) {
                    String errMsg = e.getMessage() != null ? e.getMessage() : e.toString();
                    synchronized (lock) {
                        lastError = errMsg;
                    }
                    addLog("LỖI [" + type + "]: " + errMsg);
                } finally {
                    setProgress(false, 0, "SẴN SÀNG");
                }
            }
        }).start();
        return true;
    }

    private void actionSwitch(String branch) throws Exception {
        if (!BRANCH_RE.matcher(branch).matches()) {
            throw new IllegalArgumentException("Tên nhánh không hợp lệ: " + branch);
        }
        String repo = getRepo();
        String tag = getTag();
        String zipName = branch + ".zip";
        String zipUrl = "https://github.com/" + repo + "/releases/download/" + tag + "/" + zipName;
        File zipFile = new File(cacheRoot, zipName);
        File extractDir = new File(cacheRoot, branch);

        cleanOtherBranchApks(branch);

        addLog("Đang đọc mục lục gói " + branch + " (HTTP Range)...");
        setProgress(true, 20, "ĐANG ĐỌC MỤC LỤC " + branch);
        try {
            RemoteZipDownloader.RemoteZipIndex index = RemoteZipDownloader.fetchIndex(zipUrl, 15000);
            if (!extractDir.exists() && !extractDir.mkdirs()) {
                throw new IOException("Không thể tạo thư mục cache: " + extractDir.getAbsolutePath());
            }

            JSONObject idxJson = new JSONObject();
            idxJson.put("zip_url", zipUrl);
            idxJson.put("total_size", index.totalSize);
            JSONObject entriesObj = new JSONObject();
            List<String> apkNames = new ArrayList<>();
            for (Map.Entry<String, RemoteZipDownloader.RemoteZipEntry> en : index.entries.entrySet()) {
                RemoteZipDownloader.RemoteZipEntry ze = en.getValue();
                JSONObject eo = new JSONObject();
                eo.put("offset", ze.localHeaderOffset);
                eo.put("comp_size", ze.compSize);
                eo.put("uncomp_size", ze.uncompSize);
                eo.put("method", ze.method);
                eo.put("crc32", ze.crc32);
                entriesObj.put(ze.name, eo);
                if (ze.name.toLowerCase(Locale.US).endsWith(".apk") && !ze.name.contains("/")) {
                    apkNames.add(ze.name);
                }
            }
            idxJson.put("entries", entriesObj);
            writeTextFile(new File(extractDir, "remote_index.json"), idxJson.toString());

            String manifestText = index.manifestJson;
            boolean validManifest = false;
            if (manifestText != null && !manifestText.trim().isEmpty()) {
                try {
                    JSONObject parsed = new JSONObject(manifestText);
                    if (parsed.optJSONArray("slots") != null) {
                        validManifest = true;
                    }
                } catch (Exception ignored) {
                }
            }

            if (!validManifest) {
                Collections.sort(apkNames, new Comparator<String>() {
                    @Override
                    public int compare(String a, String b) {
                        return naturalCompare(a, b);
                    }
                });
                JSONObject synth = new JSONObject();
                synth.put("branch", branch);
                synth.put("label", branch);
                JSONArray slotsArr = new JSONArray();
                for (int i = 0; i < apkNames.size(); i++) {
                    String fname = apkNames.get(i);
                    RemoteZipDownloader.RemoteZipEntry ze = index.entries.get(fname);
                    JSONObject so = new JSONObject();
                    so.put("id", i + 1);
                    so.put("file", fname);
                    so.put("size", ze != null ? ze.uncompSize : 0L);
                    so.put("sha256", "");
                    slotsArr.put(so);
                }
                synth.put("slots", slotsArr);
                manifestText = synth.toString(2);
            }

            writeTextFile(new File(extractDir, "manifest.json"), manifestText);
            pruneStaleCachedApks(extractDir, manifestText);

            prefs.edit().putString(KEY_ACTIVE_BRANCH, branch).apply();
            addLog("Đã chuyển sang nhánh '" + branch + "' (chỉ tải lẻ APK khi cài, ~1 giây).");
            return;
        } catch (RemoteZipDownloader.RangeUnsupportedException rue) {
            addLog("Server không hỗ trợ Range, chuyển sang tải trọn gói .zip...");
        }

        addLog("Đang tải gói " + branch + "...");
        setProgress(true, 10, "ĐANG TẢI " + branch);
        downloadWithProgress(zipUrl, zipFile, branch);

        if (getVerifySha()) {
            setProgress(true, 75, "KIỂM TRA SHA-256");
            Map<String, String> checksums = fetchChecksums(repo, tag);
            String expected = checksums.get(zipName);
            if (expected != null) {
                String actual = computeSha256(zipFile);
                if (!expected.equalsIgnoreCase(actual)) {
                    zipFile.delete();
                    throw new IOException("Sai mã SHA-256 cho " + zipName);
                }
                addLog("Đã xác thực SHA-256 cho " + zipName + ".");
            } else {
                addLog("Không tìm thấy checksum cho " + zipName + ", bỏ qua bước kiểm tra.");
            }
        }

        setProgress(true, 85, "ĐANG GIẢI NÉN " + branch);
        if (extractDir.exists()) {
            deleteRecursive(extractDir);
        }
        int count = safeExtractZip(zipFile, extractDir);
        zipFile.delete();

        prefs.edit().putString(KEY_ACTIVE_BRANCH, branch).apply();
        addLog("Đã chuyển sang nhánh '" + branch + "' (" + count + " file).");
    }

    private void cleanOtherBranchApks(String activeBranch) {
        File[] children = cacheRoot.listFiles();
        if (children == null) return;
        for (File child : children) {
            if (child.isDirectory() && !child.getName().equals(activeBranch)) {
                File[] files = child.listFiles();
                if (files != null) {
                    for (File f : files) {
                        String n = f.getName().toLowerCase(Locale.US);
                        if (n.endsWith(".apk") || n.endsWith(".part")) {
                            f.delete();
                        }
                    }
                }
            } else if (child.isFile() && child.getName().toLowerCase(Locale.US).endsWith(".zip")) {
                child.delete();
            }
        }
    }

    private void pruneStaleCachedApks(File branchDir, String manifestText) {
        try {
            JSONObject manifest = new JSONObject(manifestText);
            JSONArray arr = manifest.optJSONArray("slots");
            if (arr == null) return;
            Map<String, Long> sizeMap = new HashMap<>();
            Map<String, String> shaMap = new HashMap<>();
            for (int i = 0; i < arr.length(); i++) {
                JSONObject s = arr.getJSONObject(i);
                String fname = s.optString("file", "");
                if (!fname.isEmpty()) {
                    sizeMap.put(fname, s.optLong("size", 0L));
                    shaMap.put(fname, s.optString("sha256", ""));
                }
            }
            File[] files = branchDir.listFiles();
            if (files == null) return;
            for (File f : files) {
                if (f.isFile() && f.getName().toLowerCase(Locale.US).endsWith(".apk")) {
                    String fn = f.getName();
                    if (!sizeMap.containsKey(fn)) {
                        f.delete();
                        continue;
                    }
                    long expSize = sizeMap.get(fn);
                    if (expSize > 0 && f.length() != expSize) {
                        f.delete();
                        continue;
                    }
                    String expSha = shaMap.get(fn);
                    if (expSha != null && !expSha.isEmpty()) {
                        if (!expSha.equalsIgnoreCase(computeSha256(f))) {
                            f.delete();
                        }
                    }
                }
            }
        } catch (Exception ignored) {
        }
    }

    private void actionInstallOne(int slotId) throws Exception {
        ApkSlotInfo slot = findSlot(slotId);
        setProgress(true, 35, "ĐANG CÀI SLOT #" + slotId);
        installSlot(slot);
        setProgress(true, 100, "ĐÃ CÀI SLOT #" + slotId);
    }

    private void actionInstallMore(int qty) throws Exception {
        if (qty < 1) throw new IllegalArgumentException("Số lượng phải >= 1");
        List<ApkSlotInfo> targets = new ArrayList<>();
        for (ApkSlotInfo s : buildSlotList()) {
            if (!s.installed) {
                targets.add(s);
                if (targets.size() >= qty) break;
            }
        }
        if (targets.isEmpty()) {
            addLog("Không còn slot nào chưa cài.");
            return;
        }
        deploySlotsParallel(targets, "ĐANG CÀI ĐẶT");
        addLog("Đã cài đặt xong " + targets.size() + " slot.");
    }

    private void actionUpdateAll() throws Exception {
        List<ApkSlotInfo> targets = new ArrayList<>();
        for (ApkSlotInfo s : buildSlotList()) {
            if (s.installed) {
                targets.add(s);
            }
        }
        if (targets.isEmpty()) {
            addLog("Chưa có ứng dụng nào trong nhánh đang cài trên máy để cập nhật.");
            return;
        }
        deploySlotsParallel(targets, "ĐANG CẬP NHẬT");
        addLog("Đã cập nhật xong " + targets.size() + " package.");
    }

    private void actionClearData(int slotId) throws Exception {
        ApkSlotInfo slot = findSlot(slotId);
        if (!hasRoot && getUseSu()) {
            hasRoot = detectRoot();
        }
        if (!hasRoot || !getUseSu()) {
            throw new IllegalStateException("Xóa dữ liệu tự động (pm clear) yêu cầu quyền Root.");
        }
        setProgress(true, 50, "ĐANG XÓA DỮ LIỆU #" + slotId);
        CmdResult res = execSu("pm clear " + quoteArg(slot.pkg), 30000);
        if (res.exitCode != 0) {
            throw new IOException("pm clear lỗi: " + res.stderr + " " + res.stdout);
        }
        addLog("Đã xóa dữ liệu Slot #" + slotId + " (" + slot.pkg + ").");
    }

    private void actionUninstallOne(int slotId) throws Exception {
        ApkSlotInfo slot = findSlot(slotId);
        setProgress(true, 50, "ĐANG GỠ SLOT #" + slotId);
        if (!hasRoot && getUseSu()) {
            hasRoot = detectRoot();
        }
        if (hasRoot && getUseSu()) {
            CmdResult res = execSu("pm uninstall " + quoteArg(slot.pkg), 30000);
            if (res.exitCode != 0) {
                throw new IOException("pm uninstall lỗi: " + res.stderr + " " + res.stdout);
            }
            addLog("Đã gỡ bỏ Slot #" + slotId + " (" + slot.pkg + ").");
        } else {
            Intent intent = new Intent(Intent.ACTION_DELETE, Uri.parse("package:" + slot.pkg));
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            context.startActivity(intent);
            addLog("Đã mở hộp thoại gỡ cài đặt cho " + slot.pkg + ".");
        }
    }

    private void actionSyncDesired() throws Exception {
        String repo = getRepo();
        String url = "https://raw.githubusercontent.com/" + repo + "/main/desired_state.json";
        setProgress(true, 15, "ĐANG ĐỒNG BỘ CẤU HÌNH");
        String text = httpGetText(url, 8000);
        JSONObject desired = new JSONObject(text);
        String targetBranch = desired.optString("branch", "").trim();
        int revision = desired.optInt("revision", 0);
        boolean autoUpdate = desired.optBoolean("auto_update_installed", true);
        int lastRev = prefs.getInt(KEY_LAST_REV, 0);
        String currentBranch = getActiveBranch();

        if (!targetBranch.isEmpty() && (!targetBranch.equals(currentBranch) || revision > lastRev)) {
            actionSwitch(targetBranch);
            if (autoUpdate) {
                actionUpdateAll();
            }
        } else if (revision > lastRev && autoUpdate) {
            actionUpdateAll();
        } else {
            addLog("Cấu hình đã mới nhất (revision=" + revision + ", nhánh=" + currentBranch + ").");
        }
        prefs.edit().putInt(KEY_LAST_REV, revision).apply();
    }

    private ApkSlotInfo findSlot(int slotId) {
        for (ApkSlotInfo s : buildSlotList()) {
            if (s.id == slotId) return s;
        }
        throw new IllegalArgumentException("Không tìm thấy Slot #" + slotId);
    }

    private void ensureSlotApkDownloaded(
            String branch,
            final ApkSlotInfo slot,
            File apkFile,
            int threads,
            RemoteZipDownloader.ProgressListener customListener) throws Exception {
        if (apkFile.isFile() && (slot.expectedSize <= 0 || apkFile.length() == slot.expectedSize)) {
            boolean shaOk = true;
            if (getVerifySha() && slot.expectedSha256 != null && !slot.expectedSha256.isEmpty()) {
                shaOk = slot.expectedSha256.equalsIgnoreCase(computeSha256(apkFile));
            }
            if (shaOk) {
                return;
            }
            addLog("File " + slot.fileName + " trong cache bị lỗi SHA-256, đang tải lại...");
            apkFile.delete();
        }
        File branchDir = apkFile.getParentFile();
        File remoteIndexFile = new File(branchDir, "remote_index.json");
        if (!remoteIndexFile.isFile()) {
            throw new IOException("Thiếu file APK và không có mục lục từ xa: " + slot.fileName);
        }

        JSONObject idxJson = new JSONObject(readTextFile(remoteIndexFile));
        String zipUrl = idxJson.optString("zip_url", "");
        if (zipUrl.isEmpty()) {
            zipUrl = "https://github.com/" + getRepo() + "/releases/download/" + getTag() + "/" + branch + ".zip";
        }
        JSONObject entriesObj = idxJson.optJSONObject("entries");
        JSONObject entryJson = entriesObj != null ? entriesObj.optJSONObject(slot.fileName) : null;
        if (entryJson == null) {
            throw new IOException("Không tìm thấy " + slot.fileName + " trong mục lục gói " + branch + ".zip");
        }

        RemoteZipDownloader.RemoteZipEntry entry = new RemoteZipDownloader.RemoteZipEntry();
        entry.name = slot.fileName;
        entry.localHeaderOffset = entryJson.getLong("offset");
        entry.compSize = entryJson.getLong("comp_size");
        entry.uncompSize = entryJson.getLong("uncomp_size");
        entry.method = entryJson.getInt("method");
        entry.crc32 = entryJson.optLong("crc32", -1L);

        String shaToVerify = getVerifySha() ? slot.expectedSha256 : null;
        addLog("Đang tải lẻ " + slot.fileName + " (" + threads + " luồng)...");
        final int slotId = slot.id;
        RemoteZipDownloader.ProgressListener listener = customListener != null
                ? customListener
                : new RemoteZipDownloader.ProgressListener() {
                    @Override
                    public void onProgress(long downloadedBytes, long totalBytes, double speedMBps) {
                        int pct = totalBytes > 0 ? (10 + (int) (((double) downloadedBytes / totalBytes) * 65)) : 40;
                        long mbDone = downloadedBytes / (1024L * 1024L);
                        long mbTotal = Math.max(1L, totalBytes / (1024L * 1024L));
                        String speedStr = String.format(Locale.US, "%.1f", speedMBps);
                        setProgress(true, pct, "ĐANG TẢI SLOT #" + slotId + " (" + mbDone + "/" + mbTotal + " MB • " + speedStr + " MB/s)");
                    }
                };

        RemoteZipDownloader.downloadEntry(zipUrl, entry, apkFile, shaToVerify, threads, listener);

        inspectAndCacheApkPackage(branchDir, apkFile);
        try {
            PackageInfo archiveInfo = context.getPackageManager().getPackageArchiveInfo(apkFile.getAbsolutePath(), 0);
            if (archiveInfo != null && archiveInfo.packageName != null) {
                slot.pkg = archiveInfo.packageName;
                slot.apkVersionName = archiveInfo.versionName != null ? archiveInfo.versionName : "";
                slot.apkVersionCode = getVersionCodeCompat(archiveInfo);
            }
        } catch (Exception ignored) {
        }
    }

    private void installApkFile(ApkSlotInfo slot, File apkFile) throws Exception {
        if (!apkFile.isFile()) {
            throw new IOException("Thiếu file APK: " + apkFile.getAbsolutePath());
        }
        addLog("Đang cài Slot #" + slot.id + " (" + slot.pkg + ") từ " + slot.fileName + "...");

        if (!hasRoot && getUseSu()) {
            hasRoot = detectRoot();
        }
        if (hasRoot && getUseSu()) {
            String tmpApk = "/data/local/tmp/htsu_install_" + slot.id + ".apk";
            try {
                CmdResult cp = execSu("cp " + quoteArg(apkFile.getAbsolutePath()) + " " + tmpApk + " && chmod 644 " + tmpApk, 60000);
                if (cp.exitCode != 0) {
                    throw new IOException("Lỗi copy APK tạm: " + cp.stderr + " " + cp.stdout);
                }
                CmdResult inst = execSu("pm install -r " + tmpApk, 180000);
                if (inst.exitCode != 0 || !inst.stdout.toLowerCase(Locale.US).contains("success")) {
                    String rawErr = (inst.stdout + " " + inst.stderr).trim();
                    if (rawErr.contains("INSTALL_PARSE_FAILED_NO_CERTIFICATES") || rawErr.contains("did not verify")) {
                        throw new IOException("pm install thất bại: " + rawErr + " (File APK đã tải khớp 100% CRC-32/SHA-256 — lỗi do bản thân file APK gốc bị hỏng chữ ký Android v3, cần kiểm tra hoặc thay file APK gốc.)");
                    }
                    throw new IOException("pm install thất bại: " + rawErr);
                }
                addLog("Cài đặt thành công Slot #" + slot.id + " (" + slot.pkg + ").");
            } finally {
                try {
                    execSu("rm -f " + tmpApk, 10000);
                } catch (Exception ignored) {
                }
            }
        } else {
            installViaPackageInstaller(apkFile);
            addLog("Đã gửi yêu cầu cài đặt cho " + slot.fileName + " (xác nhận trên màn hình nếu được hỏi).");
        }
    }

    private void installSlot(ApkSlotInfo slot) throws Exception {
        String branch = getActiveBranch();
        File branchDir = new File(cacheRoot, branch);
        File apkFile = new File(branchDir, slot.fileName);
        ensureSlotApkDownloaded(branch, slot, apkFile, 8, null);
        installApkFile(slot, apkFile);
    }

    private static class PendingInstallItem {
        final ApkSlotInfo slot;
        final File apkFile;

        PendingInstallItem(ApkSlotInfo slot, File apkFile) {
            this.slot = slot;
            this.apkFile = apkFile;
        }
    }

    private void deploySlotsParallel(final List<ApkSlotInfo> targets, final String labelPrefix) throws Exception {
        if (targets.size() == 1) {
            installSlot(targets.get(0));
            return;
        }

        final String branch = getActiveBranch();
        final File branchDir = new File(cacheRoot, branch);
        final int totalCount = targets.size();
        final int maxParallelFiles = Math.min(5, totalCount);
        final int perFileThreads = maxParallelFiles >= 4 ? 3 : 4;

        long totalBytesCalc = 0L;
        for (ApkSlotInfo s : targets) {
            if (!s.downloaded && s.expectedSize > 0L) {
                totalBytesCalc += s.expectedSize;
            }
        }
        final long totalBytes = totalBytesCalc;
        final AtomicLong downloadedBytes = new AtomicLong(0L);
        final AtomicInteger filesDownloaded = new AtomicInteger(0);
        final AtomicInteger filesInstalled = new AtomicInteger(0);
        final AtomicInteger activeDl = new AtomicInteger(0);
        final AtomicLong lastEmitMs = new AtomicLong(System.currentTimeMillis());
        final long startMs = System.currentTimeMillis();
        final List<String> slotErrors = Collections.synchronizedList(new ArrayList<String>());
        final BlockingQueue<Object> installQ = new LinkedBlockingQueue<>();
        final Object poison = new Object();

        final Runnable emitStatus = new Runnable() {
            @Override
            public void run() {
                long elapsedMs = Math.max(50L, System.currentTimeMillis() - startMs);
                long dlBytes = downloadedBytes.get();
                double speed = (dlBytes / (1024.0 * 1024.0)) / (elapsedMs / 1000.0);
                int dlCnt = filesDownloaded.get();
                int instCnt = filesInstalled.get();
                int actCnt = Math.max(1, activeDl.get());
                long mbD = dlBytes / (1024L * 1024L);
                long mbT = totalBytes > 0 ? Math.max(1L, totalBytes / (1024L * 1024L)) : 0L;

                int pct;
                String msg;
                if (dlCnt < totalCount) {
                    double dlFrac = totalBytes > 0 ? Math.min(1.0, (double) dlBytes / totalBytes) : ((double) dlCnt / totalCount);
                    pct = 8 + (int) (dlFrac * 72.0) + (int) (((double) instCnt / totalCount) * 15.0);
                    String sizeTxt = mbT > 0 ? (mbD + "/" + mbT + " MB") : (mbD + " MB");
                    msg = String.format(Locale.US, "TẢI SONG SONG %d FILE (%s • %.1f MB/s) | CÀI %d/%d",
                            actCnt, sizeTxt, speed, instCnt, totalCount);
                } else {
                    pct = 80 + (int) (((double) instCnt / totalCount) * 18.0);
                    msg = labelPrefix + " " + instCnt + "/" + totalCount;
                }
                setProgress(true, Math.min(98, pct), msg);
            }
        };

        addLog("Bắt đầu tải song song " + totalCount + " file (tối đa " + maxParallelFiles + " file cùng lúc)...");
        emitStatus.run();

        Thread installerThread = new Thread(new Runnable() {
            @Override
            public void run() {
                while (true) {
                    Object item;
                    try {
                        item = installQ.take();
                    } catch (InterruptedException ie) {
                        return;
                    }
                    if (item == poison) {
                        return;
                    }
                    PendingInstallItem pending = (PendingInstallItem) item;
                    try {
                        installApkFile(pending.slot, pending.apkFile);
                        filesInstalled.incrementAndGet();
                        emitStatus.run();
                    } catch (Exception ex) {
                        String errMsg = "Slot #" + pending.slot.id + ": " + (ex.getMessage() != null ? ex.getMessage() : ex.toString());
                        slotErrors.add(errMsg);
                        addLog("LỖI [" + errMsg + "]");
                    }
                }
            }
        });
        installerThread.start();

        ExecutorService pool = Executors.newFixedThreadPool(maxParallelFiles);
        List<Future<Void>> futures = new ArrayList<>();
        try {
            for (final ApkSlotInfo slot : targets) {
                futures.add(pool.submit(new Callable<Void>() {
                    @Override
                    public Void call() throws Exception {
                        activeDl.incrementAndGet();
                        emitStatus.run();
                        try {
                            File apkFile = new File(branchDir, slot.fileName);
                            final long[] lastFileBytes = {0L};
                            ensureSlotApkDownloaded(branch, slot, apkFile, perFileThreads, new RemoteZipDownloader.ProgressListener() {
                                @Override
                                public void onProgress(long fileBytes, long fileTotal, double fileSpeed) {
                                    long delta = fileBytes - lastFileBytes[0];
                                    if (delta > 0L) {
                                        lastFileBytes[0] = fileBytes;
                                        downloadedBytes.addAndGet(delta);
                                    } else if (fileBytes < lastFileBytes[0]) {
                                        lastFileBytes[0] = fileBytes;
                                    }
                                    long now = System.currentTimeMillis();
                                    long prev = lastEmitMs.get();
                                    if (now - prev >= 250L && lastEmitMs.compareAndSet(prev, now)) {
                                        emitStatus.run();
                                    }
                                }
                            });
                            installQ.put(new PendingInstallItem(slot, apkFile));
                        } catch (Exception ex) {
                            String errMsg = "Slot #" + slot.id + ": " + (ex.getMessage() != null ? ex.getMessage() : ex.toString());
                            slotErrors.add(errMsg);
                            addLog("LỖI [" + errMsg + "]");
                        } finally {
                            filesDownloaded.incrementAndGet();
                            activeDl.decrementAndGet();
                            emitStatus.run();
                        }
                        return null;
                    }
                }));
            }
            for (Future<Void> f : futures) {
                try {
                    f.get();
                } catch (ExecutionException ee) {
                    Throwable cause = ee.getCause();
                    slotErrors.add(cause != null && cause.getMessage() != null ? cause.getMessage() : String.valueOf(cause));
                }
            }
        } finally {
            pool.shutdownNow();
            installQ.put(poison);
            installerThread.join();
        }

        if (!slotErrors.isEmpty()) {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < slotErrors.size(); i++) {
                if (i > 0) sb.append(" | ");
                sb.append(slotErrors.get(i));
            }
            throw new IOException("Hoàn tất một phần — lỗi: " + sb.toString());
        }
    }

    private void actionInstallRange(int fromSlot, int toSlot, String rawValue) throws Exception {
        if ((fromSlot <= 0 || toSlot <= 0) && rawValue != null) {
            Matcher m = Pattern.compile("^\\s*(\\d+)\\s*[-:]\\s*(\\d+)\\s*$").matcher(rawValue);
            if (m.find()) {
                fromSlot = Integer.parseInt(m.group(1));
                toSlot = Integer.parseInt(m.group(2));
            }
        }
        if (fromSlot <= 0 || toSlot <= 0) {
            throw new IllegalArgumentException("Phạm vi Tab không hợp lệ.");
        }
        int lo = Math.min(fromSlot, toSlot);
        int hi = Math.max(fromSlot, toSlot);
        List<ApkSlotInfo> targets = new ArrayList<>();
        for (ApkSlotInfo s : buildSlotList()) {
            if (s.id >= lo && s.id <= hi) {
                targets.add(s);
            }
        }
        if (targets.isEmpty()) {
            throw new IllegalArgumentException("Không tìm thấy Slot nào trong phạm vi #" + lo + " → #" + hi + ".");
        }
        deploySlotsParallel(targets, "ĐANG CÀI ĐẶT");
        addLog("Đã cài đặt xong phạm vi #" + lo + " → #" + hi + " (" + targets.size() + " slot).");
    }

    private void installViaPackageInstaller(File apkFile) throws Exception {
        if (Build.VERSION.SDK_INT >= 26 && !context.getPackageManager().canRequestPackageInstalls()) {
            Intent permIntent = new Intent(
                    android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:" + context.getPackageName())
            );
            permIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            context.startActivity(permIntent);
            throw new IllegalStateException("Chưa có quyền Root (hãy bật Root cho app trong Tools) hoặc bật quyền Cài ứng dụng không xác định.");
        }
        PackageInstaller installer = context.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        int sessionId = installer.createSession(params);
        PackageInstaller.Session session = null;
        try {
            session = installer.openSession(sessionId);
            try (OutputStream out = session.openWrite("base.apk", 0, apkFile.length());
                 InputStream in = new FileInputStream(apkFile)) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);
            }
            Intent callbackIntent = new Intent(context, MainActivity.class);
            int flags = Build.VERSION.SDK_INT >= 31
                    ? (PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_MUTABLE)
                    : PendingIntent.FLAG_UPDATE_CURRENT;
            PendingIntent pending = PendingIntent.getActivity(context, sessionId, callbackIntent, flags);
            session.commit(pending.getIntentSender());
        } finally {
            if (session != null) {
                try {
                    session.close();
                } catch (Exception ignored) {
                }
            }
        }
    }

    private void downloadWithProgress(String urlStr, File dest, String label) throws Exception {
        File partFile = new File(dest.getAbsolutePath() + ".part");
        HttpURLConnection conn = openFollowingRedirects(urlStr, 15000);
        try {
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                throw new IOException("Lỗi tải gói (HTTP " + code + ")");
            }
            long total = conn.getContentLengthLong();
            long downloaded = 0;
            try (InputStream in = new BufferedInputStream(conn.getInputStream());
                 FileOutputStream out = new FileOutputStream(partFile)) {
                byte[] buf = new byte[262144];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    out.write(buf, 0, n);
                    downloaded += n;
                    if (total > 0) {
                        int pct = 10 + (int) (((double) downloaded / total) * 60);
                        String mbDone = String.valueOf(downloaded / (1024 * 1024));
                        String mbTotal = String.valueOf(total / (1024 * 1024));
                        setProgress(true, pct, "ĐANG TẢI " + label + " (" + mbDone + "/" + mbTotal + " MB)");
                    } else {
                        setProgress(true, 35, "ĐANG TẢI " + label + " (" + (downloaded / (1024 * 1024)) + " MB)");
                    }
                }
            }
            if (dest.exists()) dest.delete();
            if (!partFile.renameTo(dest)) {
                throw new IOException("Không thể lưu file tải về: " + dest.getAbsolutePath());
            }
        } finally {
            conn.disconnect();
        }
    }

    private HttpURLConnection openFollowingRedirects(String urlStr, int timeoutMs) throws IOException {
        String current = urlStr;
        for (int i = 0; i < 6; i++) {
            HttpURLConnection conn = (HttpURLConnection) new URL(current).openConnection();
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(30000);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestProperty("User-Agent", "HoTroSetupUgphone/1.0");
            int code = conn.getResponseCode();
            if (code == HttpURLConnection.HTTP_MOVED_PERM || code == HttpURLConnection.HTTP_MOVED_TEMP || code == 307 || code == 308) {
                String loc = conn.getHeaderField("Location");
                conn.disconnect();
                if (loc == null || loc.isEmpty()) throw new IOException("Redirect without Location");
                current = new URL(new URL(current), loc).toString();
                continue;
            }
            return conn;
        }
        throw new IOException("Too many redirects for " + urlStr);
    }

    private String httpGetText(String urlStr, int timeoutMs) throws IOException {
        HttpURLConnection conn = openFollowingRedirects(urlStr, timeoutMs);
        try {
            int code = conn.getResponseCode();
            if (code < 200 || code >= 300) {
                throw new IOException("HTTP " + code);
            }
            try (InputStream in = conn.getInputStream();
                 ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
                byte[] buf = new byte[16384];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    bos.write(buf, 0, n);
                }
                return new String(bos.toByteArray(), StandardCharsets.UTF_8);
            }
        } finally {
            conn.disconnect();
        }
    }

    private Map<String, String> fetchChecksums(String repo, String tag) {
        Map<String, String> map = new HashMap<>();
        String url = "https://github.com/" + repo + "/releases/download/" + tag + "/checksums.sha256";
        try {
            String text = httpGetText(url, 10000);
            for (String raw : text.split("\\r?\\n")) {
                String line = raw.trim();
                if (line.isEmpty() || line.startsWith("#")) continue;
                String[] parts = line.split("\\s+", 2);
                if (parts.length == 2 && parts[0].length() == 64) {
                    String fname = parts[1].trim();
                    if (fname.startsWith("*")) fname = fname.substring(1);
                    map.put(fname, parts[0].toLowerCase(Locale.US));
                }
            }
        } catch (Exception ignored) {
        }
        return map;
    }

    private String computeSha256(File file) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(file)) {
            byte[] buf = new byte[262144];
            int n;
            while ((n = in.read(buf)) >= 0) {
                md.update(buf, 0, n);
            }
        }
        byte[] digest = md.digest();
        StringBuilder sb = new StringBuilder();
        for (byte b : digest) {
            sb.append(String.format(Locale.US, "%02x", b & 0xff));
        }
        return sb.toString();
    }

    private int safeExtractZip(File zipFile, File destDir) throws IOException {
        if (!destDir.exists()) destDir.mkdirs();
        String destCanonical = destDir.getCanonicalPath();
        int count = 0;
        try (ZipFile zf = new ZipFile(zipFile)) {
            Enumeration<? extends ZipEntry> entries = zf.entries();
            byte[] buf = new byte[131072];
            while (entries.hasMoreElements()) {
                ZipEntry entry = entries.nextElement();
                String name = entry.getName().replace('\\', '/');
                if (name.isEmpty() || name.endsWith("/")) continue;
                File outFile = new File(destDir, name);
                String outCanonical = outFile.getCanonicalPath();
                if (!outCanonical.startsWith(destCanonical + File.separator)) {
                    throw new IOException("ZipSlip blocked: " + entry.getName());
                }
                File parent = outFile.getParentFile();
                if (parent != null && !parent.exists()) parent.mkdirs();
                try (InputStream in = zf.getInputStream(entry);
                     FileOutputStream out = new FileOutputStream(outFile)) {
                    int n;
                    while ((n = in.read(buf)) >= 0) {
                        out.write(buf, 0, n);
                    }
                }
                count++;
            }
        }
        return count;
    }

    private void deleteRecursive(File f) {
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) {
                for (File k : kids) deleteRecursive(k);
            }
        }
        f.delete();
    }

    private static class CmdResult {
        int exitCode;
        String stdout;
        String stderr;
    }

    private CmdResult execCmd(String[] cmd, long timeoutMs) throws Exception {
        final Process proc = new ProcessBuilder(cmd).start();
        try {
            proc.getOutputStream().close();
        } catch (IOException ignored) {
        }
        final StringBuilder outSb = new StringBuilder();
        final StringBuilder errSb = new StringBuilder();
        Thread tOut = readStreamAsync(proc.getInputStream(), outSb);
        Thread tErr = readStreamAsync(proc.getErrorStream(), errSb);

        final AtomicBoolean timedOut = new AtomicBoolean(false);
        Thread waiter = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    proc.waitFor();
                } catch (InterruptedException ignored) {
                }
            }
        });
        waiter.start();
        waiter.join(timeoutMs);
        if (waiter.isAlive()) {
            timedOut.set(true);
            proc.destroy();
            waiter.interrupt();
        }
        tOut.join(1000);
        tErr.join(1000);

        CmdResult r = new CmdResult();
        r.exitCode = timedOut.get() ? -1 : proc.exitValue();
        r.stdout = outSb.toString();
        r.stderr = timedOut.get() ? "Command timed out" : errSb.toString();
        return r;
    }

    private Thread readStreamAsync(final InputStream is, final StringBuilder sb) {
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                try (BufferedReader br = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8))) {
                    String line;
                    while ((line = br.readLine()) != null) {
                        sb.append(line).append('\n');
                    }
                } catch (IOException ignored) {
                }
            }
        });
        t.start();
        return t;
    }

    private String quoteArg(String arg) {
        return "'" + arg.replace("'", "'\"'\"'") + "'";
    }

    private void writeTextFile(File file, String content) throws IOException {
        try (FileOutputStream fos = new FileOutputStream(file)) {
            fos.write(content.getBytes(StandardCharsets.UTF_8));
        }
    }

    private String readTextFile(File file) throws IOException {
        try (FileInputStream fis = new FileInputStream(file);
             ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = fis.read(buf)) >= 0) {
                bos.write(buf, 0, n);
            }
            return new String(bos.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    private static int naturalCompare(String a, String b) {
        Pattern p = Pattern.compile("(\\d+|\\D+)");
        Matcher ma = p.matcher(a.toLowerCase(Locale.US));
        Matcher mb = p.matcher(b.toLowerCase(Locale.US));
        while (ma.find() && mb.find()) {
            String sa = ma.group();
            String sb = mb.group();
            boolean na = Character.isDigit(sa.charAt(0));
            boolean nb = Character.isDigit(sb.charAt(0));
            int cmp;
            if (na && nb) {
                cmp = Long.compare(Long.parseLong(sa), Long.parseLong(sb));
            } else {
                cmp = sa.compareTo(sb);
            }
            if (cmp != 0) return cmp;
        }
        return a.compareToIgnoreCase(b);
    }
}
