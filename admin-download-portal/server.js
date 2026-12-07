'use strict';

const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const path = require('path');

const BASE_DIR = __dirname;
const CONFIG_PATH = path.join(BASE_DIR, 'config.json');
const INDEX_PATH = path.join(BASE_DIR, 'index.html');

function loadConfig() {
    const raw = JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
    return {
        host: process.env.HOST || raw.host || '0.0.0.0',
        port: Number(process.env.PORT || raw.port || 8080),
        admin_code: String(process.env.ADMIN_CODE || raw.admin_code || ''),
        title: String(raw.title || 'Cổng Tải Admin'),
        downloads_dir: path.resolve(BASE_DIR, raw.downloads_dir || './downloads'),
        display_ip: String(raw.display_ip || '')
    };
}

const CONFIG = loadConfig();
fs.mkdirSync(CONFIG.downloads_dir, { recursive: true });

if (!CONFIG.admin_code) {
    console.error('ERROR: admin_code is empty in config.json');
    process.exit(1);
}

const SESSION_TTL_MS = 12 * 60 * 60 * 1000;
const RATE_WINDOW_MS = 60 * 1000;
const RATE_MAX_FAILS = 5;

const sessions = new Map();
const failTracker = new Map();

function getClientIp(req) {
    return req.socket.remoteAddress || 'unknown';
}

function parseCookies(req) {
    const out = {};
    const hdr = req.headers.cookie;
    if (!hdr) return out;
    for (const part of hdr.split(';')) {
        const idx = part.indexOf('=');
        if (idx <= 0) continue;
        const k = part.slice(0, idx).trim();
        const v = part.slice(idx + 1).trim();
        out[k] = decodeURIComponent(v);
    }
    return out;
}

function getValidSessionToken(req) {
    const cookies = parseCookies(req);
    const sid = cookies.adm_sid;
    if (!sid) return null;
    const exp = sessions.get(sid);
    if (!exp) return null;
    if (Date.now() > exp) {
        sessions.delete(sid);
        return null;
    }
    return sid;
}

function isRateLimited(ip) {
    const now = Date.now();
    const record = failTracker.get(ip);
    if (!record) return false;
    if (now - record.windowStart > RATE_WINDOW_MS) {
        failTracker.delete(ip);
        return false;
    }
    return record.count >= RATE_MAX_FAILS;
}

function recordFailure(ip) {
    const now = Date.now();
    const record = failTracker.get(ip);
    if (!record || now - record.windowStart > RATE_WINDOW_MS) {
        failTracker.set(ip, { count: 1, windowStart: now });
    } else {
        record.count += 1;
    }
}

function timingSafeMatch(input, expected) {
    const a = Buffer.from(String(input), 'utf8');
    const b = Buffer.from(String(expected), 'utf8');
    if (a.length !== b.length) {
        // Run equal-length compare to keep timing uniform
        crypto.timingSafeEqual(b, b);
        return false;
    }
    return crypto.timingSafeEqual(a, b);
}

function sendJson(res, statusCode, payload, extraHeaders = {}) {
    const body = Buffer.from(JSON.stringify(payload), 'utf8');
    res.writeHead(statusCode, {
        'Content-Type': 'application/json; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        ...extraHeaders
    });
    res.end(body);
}

function readJsonBody(req, maxBytes = 16384) {
    return new Promise((resolve, reject) => {
        const chunks = [];
        let size = 0;
        req.on('data', chunk => {
            size += chunk.length;
            if (size > maxBytes) {
                reject(new Error('Body too large'));
                req.destroy();
                return;
            }
            chunks.push(chunk);
        });
        req.on('end', () => {
            try {
                const raw = Buffer.concat(chunks).toString('utf8') || '{}';
                resolve(JSON.parse(raw));
            } catch (e) {
                reject(new Error('Invalid JSON'));
            }
        });
        req.on('error', reject);
    });
}

function resolveDownloadPath(rawSegment) {
    let decoded;
    try {
        decoded = decodeURIComponent(rawSegment);
    } catch (e) {
        return null;
    }
    if (!decoded || decoded.includes('\0') || decoded.includes('/') || decoded.includes('\\')) {
        return null;
    }
    if (decoded === '.' || decoded === '..' || decoded.includes('..')) {
        return null;
    }
    const baseReal = path.resolve(CONFIG.downloads_dir);
    const candidate = path.resolve(baseReal, decoded);
    if (path.dirname(candidate) !== baseReal) {
        return null;
    }
    return { name: decoded, fullPath: candidate };
}

function listDownloadFiles() {
    const entries = fs.readdirSync(CONFIG.downloads_dir, { withFileTypes: true });
    const files = [];
    for (const ent of entries) {
        if (!ent.isFile()) continue;
        const full = path.join(CONFIG.downloads_dir, ent.name);
        const st = fs.statSync(full);
        files.push({
            name: ent.name,
            size: st.size,
            mtime: st.mtimeMs
        });
    }
    files.sort((a, b) => a.name.localeCompare(b.name, 'vi'));
    return files;
}

const server = http.createServer(async (req, res) => {
    const urlPath = (req.url || '/').split('?')[0];

    if (req.method === 'GET' && (urlPath === '/' || urlPath === '/index.html')) {
        const html = fs.readFileSync(INDEX_PATH);
        res.writeHead(200, {
            'Content-Type': 'text/html; charset=utf-8',
            'Content-Length': html.length,
            'Cache-Control': 'no-store'
        });
        res.end(html);
        return;
    }

    if (req.method === 'GET' && urlPath === '/api/me') {
        const sid = getValidSessionToken(req);
        sendJson(res, 200, {
            unlocked: Boolean(sid),
            title: CONFIG.title,
            display_ip: CONFIG.display_ip
        });
        return;
    }

    if (req.method === 'POST' && urlPath === '/api/unlock') {
        const ip = getClientIp(req);
        if (isRateLimited(ip)) {
            sendJson(res, 429, { error: 'Nhập sai quá nhiều lần. Vui lòng thử lại sau 1 phút.' });
            return;
        }
        let body;
        try {
            body = await readJsonBody(req);
        } catch (e) {
            sendJson(res, 400, { error: 'Dữ liệu không hợp lệ.' });
            return;
        }
        const code = body && body.code !== undefined ? String(body.code) : '';
        if (!timingSafeMatch(code, CONFIG.admin_code)) {
            recordFailure(ip);
            sendJson(res, 403, { error: 'Sai mã Admin!' });
            return;
        }
        failTracker.delete(ip);
        const sid = crypto.randomBytes(32).toString('hex');
        sessions.set(sid, Date.now() + SESSION_TTL_MS);
        sendJson(
            res,
            200,
            { ok: true },
            { 'Set-Cookie': `adm_sid=${sid}; HttpOnly; Path=/; SameSite=Lax` }
        );
        return;
    }

    if (req.method === 'POST' && urlPath === '/api/logout') {
        const sid = getValidSessionToken(req);
        if (sid) sessions.delete(sid);
        sendJson(
            res,
            200,
            { ok: true },
            { 'Set-Cookie': 'adm_sid=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax' }
        );
        return;
    }

    if (req.method === 'GET' && urlPath === '/api/files') {
        if (!getValidSessionToken(req)) {
            sendJson(res, 401, { error: 'Yêu cầu mã Admin.' });
            return;
        }
        sendJson(res, 200, { files: listDownloadFiles() });
        return;
    }

    if (req.method === 'GET' && urlPath.startsWith('/download/')) {
        if (!getValidSessionToken(req)) {
            sendJson(res, 401, { error: 'Yêu cầu mã Admin để tải file.' });
            return;
        }
        const rawSegment = urlPath.slice('/download/'.length);
        const target = resolveDownloadPath(rawSegment);
        if (!target) {
            sendJson(res, 400, { error: 'Tên file không hợp lệ.' });
            return;
        }
        if (!fs.existsSync(target.fullPath) || !fs.statSync(target.fullPath).isFile()) {
            sendJson(res, 404, { error: 'Không tìm thấy file.' });
            return;
        }

        const stat = fs.statSync(target.fullPath);
        const total = stat.size;
        const safeDisposition = `attachment; filename*=UTF-8''${encodeURIComponent(target.name)}`;
        const rangeHdr = req.headers.range;

        if (rangeHdr && rangeHdr.startsWith('bytes=')) {
            const parts = rangeHdr.slice('bytes='.length).split('-');
            const start = parts[0] ? parseInt(parts[0], 10) : 0;
            const end = parts[1] ? parseInt(parts[1], 10) : total - 1;
            if (Number.isNaN(start) || Number.isNaN(end) || start > end || end >= total) {
                res.writeHead(416, { 'Content-Range': `bytes */${total}` });
                res.end();
                return;
            }
            res.writeHead(206, {
                'Content-Range': `bytes ${start}-${end}/${total}`,
                'Accept-Ranges': 'bytes',
                'Content-Length': end - start + 1,
                'Content-Type': 'application/octet-stream',
                'Content-Disposition': safeDisposition,
                'Cache-Control': 'no-store'
            });
            fs.createReadStream(target.fullPath, { start, end }).pipe(res);
            return;
        }

        res.writeHead(200, {
            'Content-Type': 'application/octet-stream',
            'Content-Length': total,
            'Accept-Ranges': 'bytes',
            'Content-Disposition': safeDisposition,
            'Cache-Control': 'no-store'
        });
        fs.createReadStream(target.fullPath).pipe(res);
        return;
    }

    sendJson(res, 404, { error: 'Not found' });
});

server.listen(CONFIG.port, CONFIG.host, () => {
    console.log(`Admin Download Portal listening on http://${CONFIG.host}:${CONFIG.port}`);
    console.log(`Downloads folder: ${CONFIG.downloads_dir}`);
});
