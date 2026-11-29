// wl-switch: a Wayland connection switch for app hand-off.
//
//   wl-switch [-c CONTROL] [-m PATTERN]... [-u UID] LISTEN UPSTREAM0 [UPSTREAM1 ...]
//
// Apps use LISTEN as their WAYLAND_DISPLAY. Each accepted client gets a fresh
// connection to the *current* upstream compositor socket. Bytes and
// SCM_RIGHTS fds are forwarded verbatim in both directions; there is no
// protocol parsing. Each recvmsg chunk is re-sent with its fds attached, so
// fds never arrive after the bytes of the message that consumes them.
//
// Moving the app. A hand-off changes the target upstream and drops the
// *movable* pairs. A client with reconnect support (Qt >= 6.6,
// QT_WAYLAND_RECONNECT=1) sees EOF -> EPIPE, reconnects to LISTEN and lands
// on the new upstream.
//
// What is movable.
//   - -m PATTERN (repeatable): a pair is movable only if the client's
//     executable basename (SO_PEERCRED pid -> /proc/PID/exe) matches an
//     fnmatch PATTERN, e.g. -m 'soffice*'.
//   - Every other client (e.g. a browser the app opened from a link, which
//     inherits WAYLAND_DISPLAY but cannot reconnect) keeps its connection
//     and its upstream. It stays on the desktop where it was opened.
//   - Without -m, every pair is movable.
//
// Control.
//   - SIGUSR1: next upstream (round robin) and move.
//   - SIGUSR2: move in place (reconnect to the same upstream).
//   - SIGTERM: exit.
//   - -c CONTROL: a unix socket taking one command per connection:
//       to N     route movable clients to upstream N (no-op if already there)
//       next     same as SIGUSR1
//       status   target and live pairs
//
// -u UID: chown LISTEN and CONTROL to UID (for a switch run as root on the
// host, with sockets inside a container via /proc/PID/root/...).
//
// Every log line carries CLOCK_REALTIME in epoch seconds.microseconds.
#define _GNU_SOURCE
#include <errno.h>
#include <fnmatch.h>
#include <libgen.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define MAX_PAIRS 64
#define MAX_UP 8
#define MAX_PAT 8
#define MAX_FDS 253
#define LOG_CHUNKS 2

struct pair {
	int down, up, upidx, movable;
	unsigned long id;
	pid_t pid;
	char exe[64];
	long chunks[2], bytes[2], fds[2]; /* [0] = requests (app->comp), [1] = events */
};

static struct pair pairs[MAX_PAIRS];
static int npairs;
static const char *ups[MAX_UP];
static int nups, cur;
static const char *pats[MAX_PAT];
static int npats;
static unsigned long next_id = 1;

static void logf_(const char *fmt, ...)
{
	struct timespec t;
	va_list ap;

	clock_gettime(CLOCK_REALTIME, &t);
	printf("[wl-switch %ld.%06ld] ", (long)t.tv_sec, t.tv_nsec / 1000);
	va_start(ap, fmt);
	vprintf(fmt, ap);
	va_end(ap);
	putchar('\n');
	fflush(stdout);
}

static int unix_sock(const char *path, struct sockaddr_un *a)
{
	memset(a, 0, sizeof *a);
	a->sun_family = AF_UNIX;
	if (strlen(path) >= sizeof a->sun_path) {
		errno = ENAMETOOLONG;
		return -1;
	}
	strcpy(a->sun_path, path);
	return socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
}

static int unix_connect(const char *path)
{
	struct sockaddr_un a;
	int fd = unix_sock(path, &a);

	if (fd < 0)
		return -1;
	if (connect(fd, (struct sockaddr *)&a, sizeof a) < 0) {
		close(fd);
		return -1;
	}
	return fd;
}

static int unix_listen(const char *path, int uid)
{
	struct sockaddr_un a;
	int fd = unix_sock(path, &a);

	if (fd < 0)
		return -1;
	unlink(path);
	if (bind(fd, (struct sockaddr *)&a, sizeof a) < 0 || listen(fd, 16) < 0) {
		close(fd);
		return -1;
	}
	if (uid >= 0 && chown(path, uid, -1) < 0)
		logf_("WARNING: chown %s: %s", path, strerror(errno));
	return fd;
}

static void peer_info(int fd, struct pair *p)
{
	struct ucred cr;
	socklen_t len = sizeof cr;
	char link[64], exe[PATH_MAX];
	ssize_t n;

	p->pid = 0;
	strcpy(p->exe, "?");
	if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cr, &len) < 0 || cr.pid <= 0)
		return;
	p->pid = cr.pid;
	snprintf(link, sizeof link, "/proc/%d/exe", (int)cr.pid);
	n = readlink(link, exe, sizeof exe - 1);
	if (n > 0) {
		exe[n] = 0;
		snprintf(p->exe, sizeof p->exe, "%s", basename(exe));
	}
}

static int is_movable(const struct pair *p)
{
	if (!npats)
		return 1;
	for (int i = 0; i < npats; i++)
		if (fnmatch(pats[i], p->exe, 0) == 0)
			return 1;
	return 0;
}

static void drop_pair(int i, const char *why)
{
	struct pair *p = &pairs[i];

	logf_("pair %lu drop (%s): pid %d %s, req %ld B/%ld fds, evt %ld B/%ld fds", p->id, why,
	      (int)p->pid, p->exe, p->bytes[0], p->fds[0], p->bytes[1], p->fds[1]);
	close(p->down);
	close(p->up);
	pairs[i] = pairs[--npairs];
}

/* Route movable clients to upstream `to` and drop their pairs so they reconnect there. */
static int move_to(int to, const char *why)
{
	int moved = 0, old = cur;

	cur = to;
	logf_("SWITCH (%s) upstream %d -> %d (%s)", why, old, cur, ups[cur]);
	for (int i = npairs - 1; i >= 0; i--) {
		if (pairs[i].movable) {
			drop_pair(i, "hand-off");
			moved++;
		}
	}
	for (int i = 0; i < npairs; i++)
		logf_("pair %lu kept on upstream %d: pid %d %s (not movable)", pairs[i].id, pairs[i].upidx,
		      (int)pairs[i].pid, pairs[i].exe);
	return moved;
}

/* dir 0: app -> compositor (requests); dir 1: compositor -> app (events) */
static int forward(struct pair *p, int dir)
{
	static char buf[65536];
	union {
		char b[CMSG_SPACE(sizeof(int) * MAX_FDS)];
		struct cmsghdr align;
	} in, out;
	int from = dir ? p->up : p->down, to = dir ? p->down : p->up;
	struct iovec iov = { buf, sizeof buf };
	struct msghdr m = { .msg_iov = &iov, .msg_iovlen = 1,
			    .msg_control = in.b, .msg_controllen = sizeof in.b };
	int fds[MAX_FDS], nfds = 0, ret = 0;
	size_t off = 0;
	ssize_t n;

	n = recvmsg(from, &m, MSG_CMSG_CLOEXEC | MSG_DONTWAIT);
	if (n < 0 && (errno == EAGAIN || errno == EINTR))
		return 0;
	if (n <= 0)
		return -1;

	for (struct cmsghdr *h = CMSG_FIRSTHDR(&m); h; h = CMSG_NXTHDR(&m, h)) {
		if (h->cmsg_level == SOL_SOCKET && h->cmsg_type == SCM_RIGHTS) {
			int k = (h->cmsg_len - CMSG_LEN(0)) / sizeof(int);
			memcpy(fds + nfds, CMSG_DATA(h), k * sizeof(int));
			nfds += k;
		}
	}
	if (m.msg_flags & MSG_CTRUNC)
		logf_("pair %lu WARNING: control data truncated", p->id);

	while (off < (size_t)n) {
		struct iovec oi = { buf + off, n - off };
		struct msghdr o = { .msg_iov = &oi, .msg_iovlen = 1 };
		ssize_t w;

		if (off == 0 && nfds) {
			struct cmsghdr *h;

			o.msg_control = out.b;
			o.msg_controllen = CMSG_SPACE(sizeof(int) * nfds);
			h = CMSG_FIRSTHDR(&o);
			h->cmsg_level = SOL_SOCKET;
			h->cmsg_type = SCM_RIGHTS;
			h->cmsg_len = CMSG_LEN(sizeof(int) * nfds);
			memcpy(CMSG_DATA(h), fds, sizeof(int) * nfds);
		}
		w = sendmsg(to, &o, MSG_NOSIGNAL);
		if (w < 0) {
			if (errno == EINTR)
				continue;
			ret = -1;
			break;
		}
		off += w;
	}
	for (int k = 0; k < nfds; k++)
		close(fds[k]);

	if (p->chunks[dir] < LOG_CHUNKS)
		logf_("pair %lu %s chunk %ld: %zd B, %d fds", p->id, dir ? "evt" : "req",
		      p->chunks[dir], n, nfds);
	p->chunks[dir]++;
	p->bytes[dir] += n;
	p->fds[dir] += nfds;
	return ret;
}

static void control(int cfd)
{
	char cmd[128], out[4096];
	int c = accept4(cfd, NULL, NULL, SOCK_CLOEXEC), len = 0;
	ssize_t n;

	if (c < 0)
		return;
	struct timeval tv = { 1, 0 };
	setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
	n = read(c, cmd, sizeof cmd - 1);
	if (n <= 0) {
		close(c);
		return;
	}
	cmd[n] = 0;
	cmd[strcspn(cmd, "\r\n")] = 0;
	if (!strncmp(cmd, "to ", 3)) {
		int to = atoi(cmd + 3);
		if (to < 0 || to >= nups)
			len = snprintf(out, sizeof out, "error: no upstream %d\n", to);
		else if (to == cur)
			len = snprintf(out, sizeof out, "ok target=%d moved=0 (already there)\n", cur);
		else {
			int moved = move_to(to, "control");
			len = snprintf(out, sizeof out, "ok target=%d moved=%d\n", cur, moved);
		}
	} else if (!strcmp(cmd, "next")) {
		int moved = move_to((cur + 1) % nups, "control");
		len = snprintf(out, sizeof out, "ok target=%d moved=%d\n", cur, moved);
	} else if (!strcmp(cmd, "status")) {
		len = snprintf(out, sizeof out, "target=%d %s\n", cur, ups[cur]);
		for (int i = 0; i < npairs && len < (int)sizeof out - 128; i++)
			len += snprintf(out + len, sizeof out - len, "pair=%lu pid=%d exe=%s upstream=%d movable=%d\n",
					pairs[i].id, (int)pairs[i].pid, pairs[i].exe, pairs[i].upidx, pairs[i].movable);
	} else {
		len = snprintf(out, sizeof out, "error: unknown command '%s' (to N | next | status)\n", cmd);
	}
	if (write(c, out, len) < 0)
		logf_("control: write: %s", strerror(errno));
	close(c);
}

int main(int argc, char **argv)
{
	const char *ctl_path = NULL;
	sigset_t ss;
	int sfd, lfd, cfd = -1, uid = -1, opt;

	while ((opt = getopt(argc, argv, "c:m:u:")) != -1) {
		if (opt == 'c')
			ctl_path = optarg;
		else if (opt == 'm' && npats < MAX_PAT)
			pats[npats++] = optarg;
		else if (opt == 'u')
			uid = atoi(optarg);
		else
			goto usage;
	}
	if (argc - optind < 2 || argc - optind - 1 > MAX_UP) {
usage:
		fprintf(stderr, "usage: %s [-c CONTROL] [-m EXE_PATTERN]... [-u UID] LISTEN UPSTREAM0 [UPSTREAM1 ...]\n",
			argv[0]);
		return 2;
	}
	for (int i = optind + 1; i < argc; i++)
		ups[nups++] = argv[i];

	sigemptyset(&ss);
	sigaddset(&ss, SIGUSR1);
	sigaddset(&ss, SIGUSR2);
	sigaddset(&ss, SIGTERM);
	sigaddset(&ss, SIGINT);
	sigprocmask(SIG_BLOCK, &ss, NULL);
	sfd = signalfd(-1, &ss, SFD_CLOEXEC);
	lfd = unix_listen(argv[optind], uid);
	if (ctl_path)
		cfd = unix_listen(ctl_path, uid);
	if (sfd < 0 || lfd < 0 || (ctl_path && cfd < 0)) {
		perror("wl-switch setup");
		return 1;
	}
	logf_("listening on %s, upstream 0 = %s, movable = %s%s", argv[optind], ups[0],
	      npats ? "exe matching -m" : "all clients", ctl_path ? ", control socket on" : "");

	for (;;) {
		struct pollfd pf[3 + 2 * MAX_PAIRS];
		int dead[MAX_PAIRS] = { 0 };
		int np = 0, polled;

		pf[np++] = (struct pollfd){ .fd = lfd, .events = POLLIN };
		pf[np++] = (struct pollfd){ .fd = sfd, .events = POLLIN };
		pf[np++] = (struct pollfd){ .fd = cfd, .events = POLLIN };  /* -1 is ignored by poll */
		for (int i = 0; i < npairs; i++) {
			pf[np++] = (struct pollfd){ .fd = pairs[i].down, .events = POLLIN };
			pf[np++] = (struct pollfd){ .fd = pairs[i].up, .events = POLLIN };
		}
		polled = npairs;
		if (poll(pf, np, -1) < 0) {
			if (errno == EINTR)
				continue;
			perror("poll");
			return 1;
		}

		if (pf[1].revents & POLLIN) {
			struct signalfd_siginfo si;

			if (read(sfd, &si, sizeof si) != sizeof si)
				continue;
			if (si.ssi_signo == SIGUSR1) {
				move_to((cur + 1) % nups, "SIGUSR1");
			} else if (si.ssi_signo == SIGUSR2) {
				move_to(cur, "SIGUSR2");
			} else {
				logf_("exit");
				unlink(argv[optind]);
				if (ctl_path)
					unlink(ctl_path);
				return 0;
			}
			continue; /* pf[] indices are stale now */
		}
		if (pf[2].revents & POLLIN) {
			control(cfd);
			continue; /* a move may have changed pairs[] */
		}

		for (int i = 0; i < polled; i++) {
			short rd = pf[3 + 2 * i].revents, ru = pf[4 + 2 * i].revents;

			if ((rd & (POLLIN | POLLHUP | POLLERR)) && forward(&pairs[i], 0) < 0)
				dead[i] = 1;
			if (!dead[i] && (ru & (POLLIN | POLLHUP | POLLERR)) && forward(&pairs[i], 1) < 0)
				dead[i] = 2;
		}
		for (int i = polled - 1; i >= 0; i--)
			if (dead[i])
				drop_pair(i, dead[i] == 1 ? "app closed" : "compositor closed");

		if (pf[0].revents & POLLIN) {
			int d = accept4(lfd, NULL, NULL, SOCK_CLOEXEC), u;
			struct pair p = { 0 };

			if (d < 0)
				continue;
			if (npairs == MAX_PAIRS || (u = unix_connect(ups[cur])) < 0) {
				logf_("refusing client: upstream %d (%s) unavailable", cur, ups[cur]);
				close(d);
				continue;
			}
			p.down = d;
			p.up = u;
			p.upidx = cur;
			p.id = next_id++;
			peer_info(d, &p);
			p.movable = is_movable(&p);
			pairs[npairs++] = p;
			logf_("pair %lu accept pid %d %s (%s) -> upstream %d (%s)", p.id, (int)p.pid, p.exe,
			      p.movable ? "movable" : "stays", cur, ups[cur]);
		}
	}
}
