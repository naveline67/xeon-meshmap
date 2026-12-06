// SPDX-License-Identifier: MIT
//
// meshprobe - record which mesh tiles see the traffic of each core.
//
// For every target CPU in turn, a pinned thread sweeps a buffer that misses L2
// but stays in L3, so that core exchanges requests with every L3 slice (CHA) on
// the die. Meanwhile the mesh counters of every CHA are read. meshmap.py turns
// the resulting CSV into a physical grid.
//
// Intel Sapphire Rapids only (family 6, model 143). Bare metal, root required.
//
//   make
//   sudo ./meshprobe > run.csv
//   python3 meshmap.py run.csv --svg map.svg
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/perf_event.h>
#include <pthread.h>
#include <sched.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

#define SPR_MODEL 143
#define MAXCHA 256
#define MAXCPU 4096
#define MAXPKG 64
#define PER_PASS 4 // a CHA has four general-purpose counters

struct ev {
    const char *name;
    unsigned code, umask;
};

// CHA mesh-stop events. Intel's published Sapphire Rapids event list omits
// them; these are the Ice Lake-SP encodings, which the hardware still counts.
// umask 0x03 = both polarities of the first direction, 0x0C = of the second.
static const struct ev events[] = {
    // pass 0: AD ring (requests)
    {"VAD_UP", 0xB0, 0x03}, {"VAD_DN", 0xB0, 0x0C}, {"HAD_L", 0xB6, 0x03}, {"HAD_R", 0xB6, 0x0C},
    // pass 1: BL ring (data)
    {"VBL_UP", 0xB2, 0x03}, {"VBL_DN", 0xB2, 0x0C}, {"HBL_L", 0xB8, 0x03}, {"HBL_R", 0xB8, 0x0C},
    // pass 2: AK ring (acknowledgements)
    {"VAK_UP", 0xB1, 0x03}, {"VAK_DN", 0xB1, 0x0C}, {"HAK_L", 0xB7, 0x03}, {"HAK_R", 0xB7, 0x0C},
    // pass 3: packets entering the mesh at this tile
    {"TXV_AD_AG0", 0x92, 0x01}, {"TXV_AD_AG1", 0x92, 0x10}, {"TXH_AD", 0xA1, 0x11}, {"TXH_BL", 0xA1, 0x44},
};
#define NPASS 4
_Static_assert(sizeof events / sizeof events[0] == NPASS * PER_PASS, "event table size");

static int ncha, cha_id[MAXCHA], cha_type[MAXCHA];
static int pkg_of[MAXCPU], sibling_of[MAXCPU];
static int pmu_cpu[MAXPKG]; // CPU through which a package's uncore counters are opened
static volatile int stop_flag;
static size_t bufsz;
static int do_write, worker_cpu;

static int sys_str(char *buf, size_t n, const char *fmt, ...) {
    char path[256];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(path, sizeof path, fmt, ap);
    va_end(ap);
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    char *ok = fgets(buf, n, f);
    fclose(f);
    if (!ok) return -1;
    buf[strcspn(buf, "\n")] = 0;
    return 0;
}

// "0-3,8,10-11" -> 0 1 2 3 8 10 11
static int parse_cpulist(const char *s, int *out, int max) {
    int n = 0;
    while (*s && n < max) {
        char *end;
        long a = strtol(s, &end, 10), b = a;
        if (end == s) break;
        if (*end == '-') b = strtol(end + 1, &end, 10);
        for (long c = a; c <= b && n < max; c++) out[n++] = c;
        s = *end == ',' ? end + 1 : end;
    }
    return n;
}

static void pin(int cpu) {
    cpu_set_t *set = CPU_ALLOC(MAXCPU);
    size_t size = CPU_ALLOC_SIZE(MAXCPU);
    CPU_ZERO_S(size, set);
    CPU_SET_S(cpu, size, set);
    if (pthread_setaffinity_np(pthread_self(), size, set)) fprintf(stderr, "cannot pin to cpu %d\n", cpu);
    CPU_FREE(set);
}

static void *worker(void *arg) {
    (void)arg;
    pin(worker_cpu);
    unsigned char *buf = mmap(NULL, bufsz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (buf == MAP_FAILED) {
        perror("mmap");
        exit(1);
    }
    memset(buf, 1, bufsz);
    volatile unsigned char *p = buf;
    uint64_t sum = 0;
    while (!stop_flag)
        for (size_t i = 0; i < bufsz; i += 64) {
            if (do_write) p[i]++;
            else sum += p[i];
        }
    munmap(buf, bufsz);
    return (void *)(uintptr_t)sum;
}

static int open_counter(int type, const struct ev *e, int cpu) {
    struct perf_event_attr a;
    memset(&a, 0, sizeof a);
    a.size = sizeof a;
    a.type = type;
    a.config = e->code | (e->umask << 8);
    return syscall(SYS_perf_event_open, &a, -1, cpu, -1, 0);
}

// One row of the experiment: the counters of every CHA of one package while
// `target` (or nothing, if target < 0) runs the workload.
static void measure(int rep, int pkg, int target, int ms) {
    static int fd[MAXCHA][PER_PASS];
    static uint64_t before[MAXCHA][PER_PASS], after[MAXCHA][PER_PASS];
    pthread_t th;
    stop_flag = 0;
    if (target >= 0) {
        worker_cpu = target;
        // measure from the target's other hyperthread, so that everything this
        // process does enters the mesh at the same tile
        pin(sibling_of[target]);
        pthread_create(&th, NULL, worker, NULL);
        usleep(150 * 1000); // let the buffer settle into L2/L3
    }
    for (int pass = 0; pass < NPASS; pass++) {
        const struct ev *e = &events[pass * PER_PASS];
        for (int c = 0; c < ncha; c++)
            for (int k = 0; k < PER_PASS; k++) {
                fd[c][k] = open_counter(cha_type[c], &e[k], pmu_cpu[pkg]);
                if (fd[c][k] < 0) {
                    fprintf(stderr, "cannot open %s on CHA %d: %s%s\n", e[k].name, cha_id[c], strerror(errno),
                            errno == EACCES || errno == EPERM ? " (run as root)" : "");
                    exit(1);
                }
            }
        for (int c = 0; c < ncha; c++)
            for (int k = 0; k < PER_PASS; k++)
                if (read(fd[c][k], &before[c][k], 8) != 8) exit(1);
        usleep(ms * 1000);
        for (int c = 0; c < ncha; c++)
            for (int k = 0; k < PER_PASS; k++)
                if (read(fd[c][k], &after[c][k], 8) != 8) exit(1);
        for (int c = 0; c < ncha; c++)
            for (int k = 0; k < PER_PASS; k++) {
                printf("%d,%d,%d,%s,%d,%llu\n", rep, pkg, target, e[k].name, cha_id[c],
                       (unsigned long long)(after[c][k] - before[c][k]));
                close(fd[c][k]);
            }
    }
    if (target >= 0) {
        stop_flag = 1;
        pthread_join(th, NULL);
    }
}

// Raw CAPID6/CAPID7 of each package's power control unit: the bitmap of
// enabled L3 slices. Not needed for the map, recorded for later study.
static void print_capid(void) {
    DIR *d = opendir("/sys/bus/pci/devices");
    struct dirent *de;
    while (d && (de = readdir(d))) {
        char v[16], id[16], path[300];
        if (sys_str(v, sizeof v, "/sys/bus/pci/devices/%s/vendor", de->d_name) ||
            sys_str(id, sizeof id, "/sys/bus/pci/devices/%s/device", de->d_name))
            continue;
        if (strtol(v, NULL, 16) != 0x8086 || strtol(id, NULL, 16) != 0x325b) continue;
        snprintf(path, sizeof path, "/sys/bus/pci/devices/%s/config", de->d_name);
        int fd = open(path, O_RDONLY);
        uint32_t lo, hi;
        if (fd >= 0 && pread(fd, &lo, 4, 0x9c) == 4 && pread(fd, &hi, 4, 0xa0) == 4)
            printf("# capid: %s 0x%08x 0x%08x\n", de->d_name, lo, hi);
        if (fd >= 0) close(fd);
    }
    if (d) closedir(d);
}

static void usage(void) {
    fprintf(stderr,
            "usage: sudo ./meshprobe [options] [cpu ...] > run.csv\n"
            "  cpu ...   Linux CPUs to probe (default: one hyperthread of every core)\n"
            "  -t ms     measuring time per counter group (default 200)\n"
            "  -r n      repetitions; the analysis takes the median (default 3)\n"
            "  -m MiB    workload buffer size (default: a third of L3, 6 to 16)\n"
            "  -w        write to the buffer instead of reading it\n"
            "  -f        run even if the CPU is not Sapphire Rapids\n");
}

int main(int argc, char **argv) {
    int ms = 200, reps = 3, force = 0, mib = 0, opt;
    while ((opt = getopt(argc, argv, "t:r:m:wfh")) != -1) {
        if (opt == 't') ms = atoi(optarg);
        else if (opt == 'r') reps = atoi(optarg);
        else if (opt == 'm') mib = atoi(optarg);
        else if (opt == 'w') do_write = 1;
        else if (opt == 'f') force = 1;
        else return usage(), opt == 'h' ? 0 : 2;
    }
    if (ms < 1 || reps < 1) return usage(), 2;
    if (isatty(STDOUT_FILENO)) {
        fprintf(stderr, "output is a few megabytes of CSV: redirect it, e.g. sudo ./meshprobe > run.csv\n");
        return 2;
    }

    // CPU model
    char line[512], model_name[256] = "unknown";
    int family = -1, model = -1, stepping = -1;
    FILE *f = fopen("/proc/cpuinfo", "r");
    while (f && fgets(line, sizeof line, f) && line[0] != '\n') {
        char *val = strchr(line, ':');
        if (!val || !val[1]) continue;
        val += 2;
        val[strcspn(val, "\n")] = 0;
        if (!strncmp(line, "cpu family", 10)) family = atoi(val);
        else if (!strncmp(line, "model name", 10)) snprintf(model_name, sizeof model_name, "%s", val);
        else if (!strncmp(line, "model", 5)) model = atoi(val);
        else if (!strncmp(line, "stepping", 8)) stepping = atoi(val);
    }
    if (f) fclose(f);
    if ((family != 6 || model != SPR_MODEL) && !force) {
        fprintf(stderr,
                "%s (family %d, model %d) is not Sapphire Rapids (family 6, model %d).\n"
                "The counter encodings are untested elsewhere; use -f to try anyway.\n",
                model_name, family, model, SPR_MODEL);
        return 2;
    }

    // CHA counter units
    for (int i = 0; i < MAXCHA; i++) {
        char buf[32];
        if (sys_str(buf, sizeof buf, "/sys/bus/event_source/devices/uncore_cha_%d/type", i)) continue;
        cha_id[ncha] = i;
        cha_type[ncha++] = atoi(buf);
    }
    if (!ncha) {
        fprintf(stderr, "no uncore_cha_* counters in /sys/bus/event_source/devices.\n"
                        "They only exist on bare metal (not in a VM) with the intel_uncore driver.\n");
        return 1;
    }

    // topology
    static int online[MAXCPU], targets[MAXCPU], list[MAXCPU];
    char buf[4096];
    int nonline = 0, ntargets = 0;
    if (!sys_str(buf, sizeof buf, "/sys/devices/system/cpu/online")) nonline = parse_cpulist(buf, online, MAXCPU);
    for (int p = 0; p < MAXPKG; p++) pmu_cpu[p] = -1;
    for (int i = 0; i < nonline; i++) {
        int cpu = online[i];
        if (cpu >= MAXCPU) continue;
        pkg_of[cpu] = sys_str(buf, sizeof buf, "/sys/devices/system/cpu/cpu%d/topology/physical_package_id", cpu)
                          ? 0 : atoi(buf);
        if (pkg_of[cpu] < 0 || pkg_of[cpu] >= MAXPKG) {
            fprintf(stderr, "cpu %d: unexpected package id %d\n", cpu, pkg_of[cpu]);
            return 1;
        }
        sibling_of[cpu] = cpu;
        int n = sys_str(buf, sizeof buf, "/sys/devices/system/cpu/cpu%d/topology/thread_siblings_list", cpu)
                    ? 0 : parse_cpulist(buf, list, MAXCPU);
        for (int k = n - 1; k >= 0; k--)
            if (list[k] != cpu) sibling_of[cpu] = list[k];
        if (optind == argc && (n == 0 || list[0] == cpu)) targets[ntargets++] = cpu; // first thread of each core
    }
    for (int i = optind; i < argc; i++) {
        int cpu = atoi(argv[i]), ok = 0;
        for (int k = 0; k < nonline; k++) ok |= online[k] == cpu && cpu < MAXCPU;
        if (!ok) {
            fprintf(stderr, "cpu %s is not online\n", argv[i]);
            return 2;
        }
        targets[ntargets++] = cpu;
    }
    if (sys_str(buf, sizeof buf, "/sys/bus/event_source/devices/uncore_cha_%d/cpumask", cha_id[0])) return 1;
    int n = parse_cpulist(buf, list, MAXCPU);
    for (int k = 0; k < n; k++)
        if (list[k] < MAXCPU) pmu_cpu[pkg_of[list[k]]] = list[k];

    // workload size: must miss L2 and stay well inside L3
    if (!mib) {
        long l3_kib = sys_str(buf, sizeof buf, "/sys/devices/system/cpu/cpu%d/cache/index3/size", targets[0])
                          ? 0 : atol(buf);
        mib = l3_kib / 1024 / 3;
        mib = mib < 6 ? 6 : mib > 16 ? 16 : mib;
    }
    bufsz = (size_t)mib << 20;

    double secs = reps * (ntargets * (0.15 + NPASS * ms / 1000.0) + NPASS * ms / 1000.0);
    fprintf(stderr, "%s: %d cores to probe, %d L3 slices per package, about %.0f s\n", model_name, ntargets, ncha, secs);

    // self-describing header, then the data
    printf("# meshprobe: 1\n# model: %s\n# cpuid: family %d model %d stepping %d\n", model_name, family, model, stepping);
    printf("# settings: pass_ms %d reps %d buffer_mib %d workload %s\n", ms, reps, mib, do_write ? "write" : "read");
    print_capid();
    for (int i = 0; i < nonline; i++) {
        int cpu = online[i];
        char sib[256] = "", hp[32] = "0", mf[32] = "0";
        sys_str(sib, sizeof sib, "/sys/devices/system/cpu/cpu%d/topology/thread_siblings_list", cpu);
        sys_str(hp, sizeof hp, "/sys/devices/system/cpu/cpu%d/acpi_cppc/highest_perf", cpu);
        sys_str(mf, sizeof mf, "/sys/devices/system/cpu/cpu%d/cpufreq/cpuinfo_max_freq", cpu);
        printf("# cpu: %d package %d siblings %s highest_perf %s max_khz %s\n", cpu, pkg_of[cpu], sib[0] ? sib : "-",
               hp, mf);
    }
    printf("rep,socket,target,event,cha,count\n");
    for (int rep = 0; rep < reps; rep++)
        for (int pkg = 0; pkg < MAXPKG; pkg++) {
            int any = 0;
            for (int i = 0; i < ntargets; i++) any |= pkg_of[targets[i]] == pkg;
            if (!any) continue;
            if (pmu_cpu[pkg] < 0) {
                fprintf(stderr, "no uncore counters for package %d\n", pkg);
                return 1;
            }
            measure(rep, pkg, -1, ms); // idle baseline
            for (int i = 0; i < ntargets; i++)
                if (pkg_of[targets[i]] == pkg) measure(rep, pkg, targets[i], ms);
        }
    return 0;
}
