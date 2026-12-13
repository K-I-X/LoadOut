// Loadout.exe: unpacks the Python runtime + app appended to this exe (once per build)
// into %LOCALAPPDATA%\ModManager\app-<build id>, then runs it in this console window.
// Payload layout, written by pack.py:
//   records: u32 name_len, name (utf-8, '/' separated), u64 data_len, data
//   footer:  u64 payload_start, char build_id[16], char magic[8] = "MODMGR01"
#include <windows.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>

static int fail(const wchar_t *msg) {
    MessageBoxW(NULL, msg, L"Loadout", MB_ICONERROR);
    return 1;
}

static int read_all(FILE *f, void *buf, size_t n) { return fread(buf, 1, n, f) == n; }

static void make_parents(wchar_t *path) {
    for (wchar_t *p = path + 3; *p; p++) {  // + 3 skips "C:\"
        if (*p == L'\\') { *p = 0; CreateDirectoryW(path, NULL); *p = L'\\'; }
    }
}

static int extract(FILE *f, int64_t start, int64_t end, const wchar_t *dir) {
    static char buf[1 << 16];
    char name[1024];
    wchar_t wname[1024], out[2048];
    _fseeki64(f, start, SEEK_SET);
    while (_ftelli64(f) < end) {
        uint32_t nlen; uint64_t dlen;
        if (!read_all(f, &nlen, 4) || nlen >= sizeof name || !read_all(f, name, nlen)) return 0;
        name[nlen] = 0;
        if (!read_all(f, &dlen, 8)) return 0;
        if (!MultiByteToWideChar(CP_UTF8, 0, name, -1, wname, 1024)) return 0;
        for (wchar_t *p = wname; *p; p++) if (*p == L'/') *p = L'\\';
        swprintf(out, 2048, L"%ls\\%ls", dir, wname);
        make_parents(out);
        FILE *o = _wfopen(out, L"wb");
        if (!o) return 0;
        while (dlen) {
            size_t n = dlen < sizeof buf ? (size_t)dlen : sizeof buf;
            if (!read_all(f, buf, n) || fwrite(buf, 1, n, o) != n) { fclose(o); return 0; }
            dlen -= n;
        }
        fclose(o);
    }
    return 1;
}

int wmain(void) {
    wchar_t exe[MAX_PATH], base[MAX_PATH], dir[MAX_PATH * 2], done[MAX_PATH * 2], cmd[MAX_PATH * 6];
    if (!GetModuleFileNameW(NULL, exe, MAX_PATH)) return fail(L"Can't find my own file.");
    FILE *f = _wfopen(exe, L"rb");
    if (!f) return fail(L"Can't read Loadout.exe.");

    struct { uint64_t start; char id[16]; char magic[8]; } foot;
    _fseeki64(f, -(int64_t)sizeof foot, SEEK_END);
    int64_t end = _ftelli64(f);
    if (!read_all(f, &foot, sizeof foot) || memcmp(foot.magic, "MODMGR01", 8))
        return fail(L"Loadout.exe is damaged. Download it again.");

    if (!GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH)) return fail(L"LOCALAPPDATA is not set.");
    swprintf(dir, MAX_PATH * 2, L"%ls\\ModManager\\app-%.16hs", base, foot.id);
    swprintf(done, MAX_PATH * 2, L"%ls\\.complete", dir);

    // .complete is written last, so a run interrupted mid-unpack just unpacks again
    if (GetFileAttributesW(done) == INVALID_FILE_ATTRIBUTES) {
        wprintf(L"First start: unpacking Loadout...\n");
        swprintf(cmd, MAX_PATH * 6, L"%ls\\x", dir);
        make_parents(cmd);
        if (!extract(f, (int64_t)foot.start, end, dir)) return fail(L"Couldn't unpack Loadout. Is the disk full?");
        FILE *d = _wfopen(done, L"wb");
        if (d) fclose(d);
    }
    fclose(f);

    swprintf(cmd, MAX_PATH * 6, L"\"%ls\\python.exe\" \"%ls\\modmanager.py\"", dir, dir);
    STARTUPINFOW si = { sizeof si };
    PROCESS_INFORMATION pi;
    if (!CreateProcessW(NULL, cmd, NULL, NULL, FALSE, 0, NULL, dir, &si, &pi))
        return fail(L"Couldn't start Loadout.");
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    if (code) {  // keep the window open so the error stays readable
        wprintf(L"\nPress Enter to close.");
        getwchar();
    }
    return (int)code;
}
