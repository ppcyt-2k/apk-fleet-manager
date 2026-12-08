package com.ugphone.setuphelper;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.RandomAccessFile;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.zip.CRC32;
import java.util.zip.Inflater;
import java.util.zip.InflaterInputStream;

public final class RemoteZipDownloader {
    private static final String USER_AGENT = "HoTroSetupUgphone/1.1";
    private static final Pattern CONTENT_RANGE_PATTERN =
            Pattern.compile("bytes\\s+\\d+-\\d+/(\\d+)", Pattern.CASE_INSENSITIVE);
    private static final Pattern CONTENT_RANGE_SPAN_PATTERN =
            Pattern.compile("bytes\\s+(\\d+)-(\\d+)/(\\d+|\\*)", Pattern.CASE_INSENSITIVE);
    private static final long EOCD_SCAN_MAX = 65557L;

    public static class RangeUnsupportedException extends IOException {
        public RangeUnsupportedException(String message) {
            super(message);
        }
    }

    private static class ChecksumMismatchException extends IOException {
        ChecksumMismatchException(String message) {
            super(message);
        }
    }

    public static class RemoteZipEntry {
        public String name;
        public long localHeaderOffset;
        public long compSize;
        public long uncompSize;
        public int method;
        public long crc32 = -1L;
    }

    public static class RemoteZipIndex {
        public String originalUrl;
        public String resolvedUrl;
        public long totalSize;
        public Map<String, RemoteZipEntry> entries = new LinkedHashMap<>();
        public String manifestJson;
    }

    public interface ProgressListener {
        void onProgress(long downloadedBytes, long totalBytes, double speedMBps);
    }

    private static class ResolvedTarget {
        String resolvedUrl;
        long totalSize;
    }

    private RemoteZipDownloader() {
    }

    public static RemoteZipIndex fetchIndex(String zipUrl, int timeoutMs) throws IOException {
        ResolvedTarget target = resolveRangeTarget(zipUrl, timeoutMs);
        long totalSize = target.totalSize;
        if (totalSize < 22L) {
            throw new IOException("Remote file is too small to be a ZIP archive (" + totalSize + " bytes).");
        }

        long tailStart = Math.max(0L, totalSize - EOCD_SCAN_MAX);
        byte[] tail = fetchRange(target.resolvedUrl, tailStart, totalSize - 1L, timeoutMs);

        int eocdPos = -1;
        for (int i = tail.length - 22; i >= 0; i--) {
            if (u32(tail, i) == 0x06054b50L) {
                int commentLen = u16(tail, i + 20);
                if (i + 22 + commentLen <= tail.length) {
                    eocdPos = i;
                    break;
                }
            }
        }
        if (eocdPos < 0) {
            throw new IOException("ZIP End of Central Directory (EOCD) not found.");
        }

        long entriesOnDisk = u16(tail, eocdPos + 8);
        long totalEntries = u16(tail, eocdPos + 10);
        long cdSize = u32(tail, eocdPos + 12);
        long cdOffset = u32(tail, eocdPos + 16);

        boolean needZip64 = cdSize == 0xFFFFFFFFL
                || cdOffset == 0xFFFFFFFFL
                || entriesOnDisk == 0xFFFFL
                || totalEntries == 0xFFFFL;

        if (needZip64) {
            int locPos = eocdPos - 20;
            if (locPos < 0 || u32(tail, locPos) != 0x07064b50L) {
                throw new IOException("ZIP64 EOCD Locator not found.");
            }
            long zip64EocdOffset = i64(tail, locPos + 8);
            byte[] z64 = fetchRange(target.resolvedUrl, zip64EocdOffset, zip64EocdOffset + 55L, timeoutMs);
            if (z64.length < 56 || u32(z64, 0) != 0x06064b50L) {
                throw new IOException("Invalid ZIP64 EOCD header.");
            }
            cdSize = i64(z64, 40);
            cdOffset = i64(z64, 48);
        }

        if (cdSize < 0 || cdOffset < 0 || cdOffset + cdSize > totalSize || cdSize > 64L * 1024L * 1024L) {
            throw new IOException("Invalid ZIP Central Directory bounds.");
        }

        byte[] cdBytes;
        if (cdOffset >= tailStart && (cdOffset - tailStart) + cdSize <= tail.length) {
            int relStart = (int) (cdOffset - tailStart);
            cdBytes = new byte[(int) cdSize];
            System.arraycopy(tail, relStart, cdBytes, 0, (int) cdSize);
        } else {
            cdBytes = fetchRange(target.resolvedUrl, cdOffset, cdOffset + cdSize - 1L, timeoutMs);
        }

        RemoteZipIndex index = new RemoteZipIndex();
        index.originalUrl = zipUrl;
        index.resolvedUrl = target.resolvedUrl;
        index.totalSize = totalSize;

        int pos = 0;
        while (pos + 46 <= cdBytes.length) {
            if (u32(cdBytes, pos) != 0x02014b50L) {
                throw new IOException("Corrupt Central Directory entry at offset " + pos);
            }
            int flags = u16(cdBytes, pos + 8);
            int method = u16(cdBytes, pos + 10);
            long crc32 = u32(cdBytes, pos + 16);
            long compSize = u32(cdBytes, pos + 20);
            long uncompSize = u32(cdBytes, pos + 24);
            int nameLen = u16(cdBytes, pos + 28);
            int extraLen = u16(cdBytes, pos + 30);
            int commentLen = u16(cdBytes, pos + 32);
            long localHeaderOffset = u32(cdBytes, pos + 42);

            int nameStart = pos + 46;
            int extraStart = nameStart + nameLen;
            int nextPos = extraStart + extraLen + commentLen;
            if (nextPos > cdBytes.length) {
                throw new IOException("Truncated Central Directory entry.");
            }

            String name = new String(cdBytes, nameStart, nameLen, StandardCharsets.UTF_8).replace('\\', '/');

            if (extraLen >= 4 && (compSize == 0xFFFFFFFFL || uncompSize == 0xFFFFFFFFL || localHeaderOffset == 0xFFFFFFFFL)) {
                int ep = extraStart;
                int extraEnd = extraStart + extraLen;
                while (ep + 4 <= extraEnd) {
                    int headerId = u16(cdBytes, ep);
                    int fieldSize = u16(cdBytes, ep + 2);
                    int dataPos = ep + 4;
                    if (dataPos + fieldSize > extraEnd) {
                        break;
                    }
                    if (headerId == 0x0001) {
                        int fp = dataPos;
                        if (uncompSize == 0xFFFFFFFFL && fp + 8 <= dataPos + fieldSize) {
                            uncompSize = i64(cdBytes, fp);
                            fp += 8;
                        }
                        if (compSize == 0xFFFFFFFFL && fp + 8 <= dataPos + fieldSize) {
                            compSize = i64(cdBytes, fp);
                            fp += 8;
                        }
                        if (localHeaderOffset == 0xFFFFFFFFL && fp + 8 <= dataPos + fieldSize) {
                            localHeaderOffset = i64(cdBytes, fp);
                        }
                        break;
                    }
                    ep = dataPos + fieldSize;
                }
            }

            if (!name.isEmpty() && !name.endsWith("/")) {
                RemoteZipEntry entry = new RemoteZipEntry();
                entry.name = name;
                entry.method = method;
                entry.crc32 = crc32;
                entry.compSize = compSize;
                entry.uncompSize = uncompSize;
                entry.localHeaderOffset = localHeaderOffset;
                index.entries.put(name, entry);
            }

            pos = nextPos;
        }

        RemoteZipEntry manifestEntry = index.entries.get("manifest.json");
        if (manifestEntry != null && manifestEntry.compSize <= 4L * 1024L * 1024L) {
            byte[] rawManifest = fetchSmallEntryBytes(target.resolvedUrl, totalSize, manifestEntry, timeoutMs);
            index.manifestJson = new String(rawManifest, StandardCharsets.UTF_8);
        }

        return index;
    }

    public static void downloadEntry(
            final String zipUrl,
            final RemoteZipEntry entry,
            File destFile,
            String expectedSha256,
            int threads,
            final ProgressListener listener) throws Exception {
        try {
            downloadEntryOnce(zipUrl, entry, destFile, expectedSha256, threads, listener);
        } catch (ChecksumMismatchException cme) {
            if (threads > 1) {
                downloadEntryOnce(zipUrl, entry, destFile, expectedSha256, 1, listener);
            } else {
                throw cme;
            }
        }
    }

    private static void downloadEntryOnce(
            final String zipUrl,
            final RemoteZipEntry entry,
            File destFile,
            String expectedSha256,
            int threads,
            final ProgressListener listener) throws Exception {
        if (entry == null) {
            throw new IllegalArgumentException("RemoteZipEntry is null.");
        }
        if (entry.method != 0 && entry.method != 8) {
            throw new IOException("Unsupported ZIP compression method " + entry.method + " for " + entry.name);
        }

        final int timeoutMs = 20000;
        ResolvedTarget target = resolveRangeTarget(zipUrl, timeoutMs);
        final AtomicReference<String> activeUrlRef = new AtomicReference<>(target.resolvedUrl);

        byte[] lh = fetchRange(activeUrlRef.get(), entry.localHeaderOffset, entry.localHeaderOffset + 29L, timeoutMs);
        if (lh.length < 30 || u32(lh, 0) != 0x04034b50L) {
            throw new IOException("Invalid ZIP Local File Header for " + entry.name);
        }
        int lhNameLen = u16(lh, 26);
        int lhExtraLen = u16(lh, 28);
        final long dataStart = entry.localHeaderOffset + 30L + lhNameLen + lhExtraLen;
        final long compSize = entry.compSize;

        File parent = destFile.getParentFile();
        if (parent != null && !parent.exists()) {
            parent.mkdirs();
        }

        File finalPartFile = new File(destFile.getAbsolutePath() + ".part");
        File rawPartFile = (entry.method == 8)
                ? new File(destFile.getAbsolutePath() + ".deflate.part")
                : finalPartFile;

        if (finalPartFile.exists()) finalPartFile.delete();
        if (rawPartFile.exists()) rawPartFile.delete();

        try {
            if (compSize == 0L) {
                try (FileOutputStream fos = new FileOutputStream(rawPartFile)) {
                    // Empty entry
                }
            } else {
                try (RandomAccessFile raf = new RandomAccessFile(rawPartFile, "rw")) {
                    raf.setLength(compSize);
                }

                int numThreads = (compSize < 4L * 1024L * 1024L)
                        ? 1
                        : Math.max(1, Math.min(threads, 8));

                final AtomicLong downloadedAtomic = new AtomicLong(0L);
                final AtomicLong lastEmitMs = new AtomicLong(System.currentTimeMillis());
                final long startMs = System.currentTimeMillis();
                final Object progressLock = new Object();

                long chunkSize = (compSize + numThreads - 1L) / numThreads;
                ExecutorService pool = Executors.newFixedThreadPool(numThreads);
                List<Future<Void>> futures = new ArrayList<>();

                try {
                    for (int t = 0; t < numThreads; t++) {
                        final long relStart = t * chunkSize;
                        if (relStart >= compSize) {
                            break;
                        }
                        final long relEnd = Math.min(compSize - 1L, (t + 1) * chunkSize - 1L);
                        final long expectedChunkBytes = relEnd - relStart + 1L;
                        final File targetFile = rawPartFile;

                        futures.add(pool.submit(new Callable<Void>() {
                            @Override
                            public Void call() throws Exception {
                                downloadSliceWithRetry(
                                        zipUrl,
                                        activeUrlRef,
                                        targetFile,
                                        dataStart + relStart,
                                        relStart,
                                        expectedChunkBytes,
                                        compSize,
                                        timeoutMs,
                                        downloadedAtomic,
                                        lastEmitMs,
                                        startMs,
                                        progressLock,
                                        listener);
                                return null;
                            }
                        }));
                    }

                    for (Future<Void> f : futures) {
                        try {
                            f.get();
                        } catch (ExecutionException ee) {
                            Throwable cause = ee.getCause();
                            if (cause instanceof Exception) {
                                throw (Exception) cause;
                            }
                            throw new IOException(cause);
                        }
                    }
                } finally {
                    pool.shutdownNow();
                }

                if (listener != null) {
                    long elapsedMs = Math.max(1L, System.currentTimeMillis() - startMs);
                    double speedMBps = (compSize / (1024.0 * 1024.0)) / (elapsedMs / 1000.0);
                    listener.onProgress(compSize, compSize, speedMBps);
                }
            }

            if (entry.method == 8) {
                Inflater inflater = new Inflater(true);
                try (InflaterInputStream iis = new InflaterInputStream(new FileInputStream(rawPartFile), inflater, 131072);
                     FileOutputStream fos = new FileOutputStream(finalPartFile)) {
                    byte[] buf = new byte[131072];
                    int n;
                    while ((n = iis.read(buf)) >= 0) {
                        fos.write(buf, 0, n);
                    }
                } finally {
                    inflater.end();
                    rawPartFile.delete();
                }
            }

            if (entry.crc32 >= 0L) {
                long actualCrc = computeCrc32(finalPartFile);
                if (actualCrc != (entry.crc32 & 0xFFFFFFFFL)) {
                    throw new ChecksumMismatchException(String.format(
                            Locale.US,
                            "Sai mã CRC-32 cho %s (kỳ vọng %08x, nhận %08x)",
                            entry.name,
                            entry.crc32 & 0xFFFFFFFFL,
                            actualCrc));
                }
            }

            if (expectedSha256 != null && !expectedSha256.trim().isEmpty()) {
                String actual = computeSha256(finalPartFile);
                if (!expectedSha256.trim().equalsIgnoreCase(actual)) {
                    throw new ChecksumMismatchException("Sai mã SHA-256 cho " + entry.name + " (nhận " + actual + ")");
                }
            }

            if (destFile.exists() && !destFile.delete()) {
                throw new IOException("Không thể ghi đè file cũ: " + destFile.getAbsolutePath());
            }
            if (!finalPartFile.renameTo(destFile)) {
                throw new IOException("Không thể lưu file APK: " + destFile.getAbsolutePath());
            }
        } catch (Exception ex) {
            rawPartFile.delete();
            finalPartFile.delete();
            throw ex;
        }
    }

    private static void downloadSliceWithRetry(
            String originalUrl,
            AtomicReference<String> activeUrlRef,
            File targetFile,
            long remoteStart,
            long localStart,
            long expectedBytes,
            long totalEntryBytes,
            int timeoutMs,
            AtomicLong downloadedAtomic,
            AtomicLong lastEmitMs,
            long startMs,
            Object progressLock,
            ProgressListener listener) throws IOException {
        long chunkDone = 0L;
        int maxRetries = 3;
        IOException lastError = null;

        for (int attempt = 0; attempt <= maxRetries; attempt++) {
            HttpURLConnection conn = null;
            try {
                long reqRemoteStart = remoteStart + chunkDone;
                long reqRemoteEnd = remoteStart + expectedBytes - 1L;
                if (chunkDone >= expectedBytes) {
                    return;
                }

                String urlToUse = activeUrlRef.get();
                conn = openRangeConnection(urlToUse, reqRemoteStart, reqRemoteEnd, timeoutMs);
                int code = conn.getResponseCode();
                if (code == 403 || code == 410) {
                    conn.disconnect();
                    conn = null;
                    ResolvedTarget refreshed = resolveRangeTarget(originalUrl, timeoutMs);
                    activeUrlRef.set(refreshed.resolvedUrl);
                    conn = openRangeConnection(refreshed.resolvedUrl, reqRemoteStart, reqRemoteEnd, timeoutMs);
                    code = conn.getResponseCode();
                }
                if (code == 200) {
                    throw new RangeUnsupportedException("Server returned HTTP 200 instead of 206 Partial Content.");
                }
                if (code != 206) {
                    throw new IOException("HTTP " + code + " during Range download");
                }
                verifyContentRange(conn.getHeaderField("Content-Range"), reqRemoteStart, reqRemoteEnd);

                try (InputStream in = conn.getInputStream();
                     RandomAccessFile raf = new RandomAccessFile(targetFile, "rw")) {
                    raf.seek(localStart + chunkDone);
                    byte[] buf = new byte[131072];
                    while (chunkDone < expectedBytes) {
                        int toRead = (int) Math.min(buf.length, expectedBytes - chunkDone);
                        int n = in.read(buf, 0, toRead);
                        if (n < 0) {
                            break;
                        }
                        if (n == 0) {
                            continue;
                        }
                        raf.write(buf, 0, n);
                        chunkDone += n;
                        long totalDone = downloadedAtomic.addAndGet(n);

                        if (listener != null) {
                            long now = System.currentTimeMillis();
                            long prev = lastEmitMs.get();
                            if (now - prev >= 250L && lastEmitMs.compareAndSet(prev, now)) {
                                long elapsedMs = Math.max(1L, now - startMs);
                                double speedMBps = (totalDone / (1024.0 * 1024.0)) / (elapsedMs / 1000.0);
                                synchronized (progressLock) {
                                    listener.onProgress(Math.min(totalDone, totalEntryBytes), totalEntryBytes, speedMBps);
                                }
                            }
                        }
                    }
                }

                if (chunkDone == expectedBytes) {
                    return;
                }
                lastError = new EOFException("Short read on chunk: expected " + expectedBytes + ", got " + chunkDone);
            } catch (RangeUnsupportedException rue) {
                throw rue;
            } catch (IOException ioe) {
                lastError = ioe;
            } finally {
                if (conn != null) {
                    conn.disconnect();
                }
            }

            if (attempt < maxRetries) {
                try {
                    Thread.sleep(300L * (attempt + 1));
                } catch (InterruptedException ie) {
                    Thread.currentThread().interrupt();
                    throw new IOException("Interrupted during download retry.", ie);
                }
            }
        }

        throw lastError != null ? lastError : new IOException("Failed to download Range slice.");
    }

    private static byte[] fetchSmallEntryBytes(
            String resolvedUrl,
            long totalSize,
            RemoteZipEntry entry,
            int timeoutMs) throws IOException {
        long fetchEnd = Math.min(totalSize - 1L, entry.localHeaderOffset + 30L + 512L + entry.compSize);
        byte[] window = fetchRange(resolvedUrl, entry.localHeaderOffset, fetchEnd, timeoutMs);
        if (window.length < 30 || u32(window, 0) != 0x04034b50L) {
            throw new IOException("Invalid local header for " + entry.name);
        }
        int nameLen = u16(window, 26);
        int extraLen = u16(window, 28);
        int dataRel = 30 + nameLen + extraLen;
        byte[] compBytes;
        if (dataRel + entry.compSize <= window.length) {
            compBytes = new byte[(int) entry.compSize];
            System.arraycopy(window, dataRel, compBytes, 0, (int) entry.compSize);
        } else {
            long start = entry.localHeaderOffset + dataRel;
            compBytes = fetchRange(resolvedUrl, start, start + entry.compSize - 1L, timeoutMs);
        }

        if (entry.method == 0) {
            return compBytes;
        }
        if (entry.method == 8) {
            Inflater inflater = new Inflater(true);
            try (InflaterInputStream iis = new InflaterInputStream(new ByteArrayInputStream(compBytes), inflater);
                 ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
                byte[] buf = new byte[16384];
                int n;
                while ((n = iis.read(buf)) >= 0) {
                    bos.write(buf, 0, n);
                }
                return bos.toByteArray();
            } finally {
                inflater.end();
            }
        }
        throw new IOException("Unsupported compression method for " + entry.name);
    }

    private static ResolvedTarget resolveRangeTarget(String urlStr, int timeoutMs) throws IOException {
        String current = urlStr;
        for (int i = 0; i < 6; i++) {
            HttpURLConnection conn = openRangeConnection(current, 0L, 0L, timeoutMs);
            try {
                int code = conn.getResponseCode();
                if (code == HttpURLConnection.HTTP_MOVED_PERM
                        || code == HttpURLConnection.HTTP_MOVED_TEMP
                        || code == 303
                        || code == 307
                        || code == 308) {
                    String loc = conn.getHeaderField("Location");
                    if (loc == null || loc.trim().isEmpty()) {
                        throw new IOException("Redirect without Location header.");
                    }
                    current = new URL(new URL(current), loc).toString();
                    continue;
                }
                if (code == 200) {
                    throw new RangeUnsupportedException("Server does not support HTTP Range requests (HTTP 200).");
                }
                if (code != 206) {
                    throw new IOException("HTTP " + code + " probing remote ZIP.");
                }
                String contentRange = conn.getHeaderField("Content-Range");
                if (contentRange == null) {
                    throw new RangeUnsupportedException("Missing Content-Range header in HTTP 206 response.");
                }
                Matcher m = CONTENT_RANGE_PATTERN.matcher(contentRange.trim());
                if (!m.find()) {
                    throw new RangeUnsupportedException("Unrecognized Content-Range header: " + contentRange);
                }
                ResolvedTarget target = new ResolvedTarget();
                target.resolvedUrl = conn.getURL().toString();
                target.totalSize = Long.parseLong(m.group(1));
                return target;
            } finally {
                conn.disconnect();
            }
        }
        throw new IOException("Too many redirects for " + urlStr);
    }

    private static byte[] fetchRange(String resolvedUrl, long start, long end, int timeoutMs) throws IOException {
        HttpURLConnection conn = openRangeConnection(resolvedUrl, start, end, timeoutMs);
        try {
            int code = conn.getResponseCode();
            if (code == 200) {
                throw new RangeUnsupportedException("Server returned HTTP 200 for Range request.");
            }
            if (code != 206) {
                throw new IOException("HTTP " + code + " reading Range bytes=" + start + "-" + end);
            }
            verifyContentRange(conn.getHeaderField("Content-Range"), start, end);
            long expected = end - start + 1L;
            try (InputStream in = conn.getInputStream();
                 ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(expected, 1024L * 1024L))) {
                byte[] buf = new byte[32768];
                while (bos.size() < expected) {
                    int n = in.read(buf);
                    if (n < 0) {
                        break;
                    }
                    bos.write(buf, 0, n);
                }
                byte[] result = bos.toByteArray();
                if (result.length != expected) {
                    throw new EOFException("Expected " + expected + " bytes, got " + result.length);
                }
                return result;
            }
        } finally {
            conn.disconnect();
        }
    }

    private static HttpURLConnection openRangeConnection(
            String urlStr,
            long start,
            long end,
            int timeoutMs) throws IOException {
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        conn.setConnectTimeout(timeoutMs);
        conn.setReadTimeout(30000);
        conn.setInstanceFollowRedirects(false);
        conn.setRequestProperty("User-Agent", USER_AGENT);
        conn.setRequestProperty("Accept-Encoding", "identity");
        conn.setRequestProperty("Range", "bytes=" + start + "-" + end);
        return conn;
    }

    private static void verifyContentRange(String contentRange, long expectedStart, long expectedEnd) throws IOException {
        if (contentRange == null) {
            throw new IOException("Missing Content-Range header in HTTP 206 response.");
        }
        Matcher m = CONTENT_RANGE_SPAN_PATTERN.matcher(contentRange.trim());
        if (!m.find()) {
            throw new IOException("Invalid Content-Range header: " + contentRange);
        }
        long actualStart = Long.parseLong(m.group(1));
        long actualEnd = Long.parseLong(m.group(2));
        if (actualStart != expectedStart || actualEnd < expectedStart) {
            throw new IOException(
                    "Content-Range mismatch: requested " + expectedStart + "-" + expectedEnd
                            + ", got " + actualStart + "-" + actualEnd);
        }
    }

    private static long computeCrc32(File file) throws IOException {
        CRC32 crc = new CRC32();
        try (InputStream in = new FileInputStream(file)) {
            byte[] buf = new byte[262144];
            int n;
            while ((n = in.read(buf)) >= 0) {
                crc.update(buf, 0, n);
            }
        }
        return crc.getValue() & 0xFFFFFFFFL;
    }

    private static String computeSha256(File file) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(file)) {
            byte[] buf = new byte[262144];
            int n;
            while ((n = in.read(buf)) >= 0) {
                md.update(buf, 0, n);
            }
        }
        byte[] digest = md.digest();
        StringBuilder sb = new StringBuilder(digest.length * 2);
        for (byte b : digest) {
            sb.append(String.format(Locale.US, "%02x", b & 0xff));
        }
        return sb.toString();
    }

    private static int u16(byte[] b, int off) {
        return (b[off] & 0xFF) | ((b[off + 1] & 0xFF) << 8);
    }

    private static long u32(byte[] b, int off) {
        return (b[off] & 0xFFL)
                | ((b[off + 1] & 0xFFL) << 8)
                | ((b[off + 2] & 0xFFL) << 16)
                | ((b[off + 3] & 0xFFL) << 24);
    }

    private static long i64(byte[] b, int off) {
        long lo = u32(b, off);
        long hi = u32(b, off + 4);
        return lo | (hi << 32);
    }
}
