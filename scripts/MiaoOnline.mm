// MiaoOnline.mm — PlayOnline (Server MiaoVN) iOS dylib for EA SPORTS FC 27 (NX2Apple / nxnative)
// - Pastel-pink glass "PlayOnline" pill button right below Play on Launcher (auto-hides in game)
// - Modal sheet: Server MiaoVN toggle, Sảnh Chung (LOBBY) / Phòng Riêng (4-digit code + Tạo mã + Copy),
//   live Ping & room player count, and duplicate-User hint
// - Persistent TCP_NODELAY virtual-LAN tunnel to 180.93.118.253 (port 443, fallback 11452)
// - DYLD_INTERPOSE virtual interface utun99 (10.77.0.x/24), getenv(DM_NETWORK/DM_LAN_PEERS),
//   if_nametoindex("utun99") -> 99, and transparent UDP-over-TCP tunneling with loopback wakeups.

#ifndef __APPLE_USE_RFC_3542
#define __APPLE_USE_RFC_3542 1
#endif

#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#import <QuartzCore/QuartzCore.h>

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

// ============================================================================
// Configuration & Wire Protocol (matches /opt/miao-relay/relay.py v1.0)
// ============================================================================
static const char *const MIAO_SERVER_HOST = "180.93.118.253";
static const uint16_t MIAO_PORT_PRIMARY = 443;
static const uint16_t MIAO_PORT_FALLBACK = 11452;

static const uint8_t MSG_JOIN = 0x01;
static const uint8_t MSG_WELCOME = 0x02;
static const uint8_t MSG_PEER_UPDATE = 0x03;
static const uint8_t MSG_UDP_PACKET = 0x04;
static const uint8_t MSG_PING = 0x05;
static const uint8_t MSG_PONG = 0x06;

static const uint8_t WAKE_MAGIC[4] = {'M', 'I', 'A', 'O'};
static const unsigned int MIAO_VIRTUAL_IFINDEX = 99;

#define MAX_TRACKED_FDS 4096
#define MAX_INBOUND_QUEUE 256
#define MAX_PEERS 16
#define MAX_UDP_PAYLOAD 16384

// UserDefaults keys
static NSString *const kPrefEnabled = @"MiaoOnline_Enabled_v1";
static NSString *const kPrefModePrivate = @"MiaoOnline_ModePrivate_v1";
static NSString *const kPrefRoomCode = @"MiaoOnline_RoomCode_v1";

// ============================================================================
// Shared Relay State (Thread-Safe)
// ============================================================================
typedef struct {
    uint32_t src_ip_be;    // network byte order
    uint16_t src_port_be;  // network byte order
    uint16_t dst_port_host;
    uint16_t len;
    uint8_t *data;
} MiaoPacket;

typedef struct {
    bool tracked;
    bool is_ipv4_udp;
    uint16_t local_port_host;
    bool virt_connected;
    uint32_t virt_peer_ip_be;
    uint16_t virt_peer_port_be;
} MiaoSockInfo;

static pthread_mutex_t g_state_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_send_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_queue_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_sock_mu = PTHREAD_MUTEX_INITIALIZER;

static volatile bool g_enabled = false;
static volatile bool g_connected = false;
static volatile bool g_connecting = false;
static volatile bool g_in_game = false;
static volatile int g_ping_ms = -1;
static volatile uint32_t g_config_gen = 1;

static char g_room_code[40] = "LOBBY";
static uint32_t g_assigned_ip_be = 0; // network byte order (10.77.0.x)
static uint32_t g_peers_be[MAX_PEERS];
static int g_peer_count = 0;
static char g_peers_csv[512] = "";

static int g_relay_fd = -1;
static int g_wake_tx_fd = -1;

static MiaoSockInfo g_socks[MAX_TRACKED_FDS];
static MiaoPacket g_in_queue[MAX_INBOUND_QUEUE];
static int g_q_count = 0;

// Track synthetic ifaddrs pointers so freeifaddrs() frees them cleanly
typedef struct MiaoSynthIfNode {
    struct ifaddrs ifa;
    struct sockaddr_in addr;
    struct sockaddr_in mask;
    struct sockaddr_in bcast;
    char name[16];
    struct ifaddrs *real_head;
    struct MiaoSynthIfNode *alloc_next;
} MiaoSynthIfNode;

static pthread_mutex_t g_if_mu = PTHREAD_MUTEX_INITIALIZER;
static MiaoSynthIfNode *g_synth_allocs = NULL;

static _Thread_local int t_hook_depth = 0;

// ============================================================================
// Helpers
// ============================================================================
static uint64_t now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)(ts.tv_nsec / 1000ULL);
}

static inline bool is_virtual_subnet_be(uint32_t ip_be) {
    uint32_t ip = ntohl(ip_be);
    return ((ip >> 16) & 0xFFFFu) == ((10u << 8) | 77u); // 10.77.0.0/16
}

static inline bool is_broadcast_or_mcast_be(uint32_t ip_be) {
    uint32_t ip = ntohl(ip_be);
    if (ip == 0xFFFFFFFFu) return true;
    if (((ip >> 16) & 0xFFFFu) == ((10u << 8) | 77u) && (ip & 0xFFu) == 0xFFu) return true;
    if ((ip >> 28) == 0xEu) return true; // 224.0.0.0/4
    return false;
}

static inline bool should_tunnel_dst_be(uint32_t ip_be) {
    if (!g_enabled || !g_connected || g_assigned_ip_be == 0) return false;
    return is_virtual_subnet_be(ip_be) || is_broadcast_or_mcast_be(ip_be);
}

static void rebuild_peers_csv_locked(void) {
    g_peers_csv[0] = '\0';
    size_t pos = 0;
    for (int i = 0; i < g_peer_count; i++) {
        struct in_addr a;
        a.s_addr = g_peers_be[i];
        char ipbuf[INET_ADDRSTRLEN];
        if (!inet_ntop(AF_INET, &a, ipbuf, sizeof(ipbuf))) continue;
        size_t n = strlen(ipbuf);
        if (pos + n + 2 >= sizeof(g_peers_csv)) break;
        if (pos > 0) g_peers_csv[pos++] = ',';
        memcpy(g_peers_csv + pos, ipbuf, n);
        pos += n;
        g_peers_csv[pos] = '\0';
    }
    setenv("DM_NETWORK", "lan", 1);
    setenv("DM_LAN_PEERS", g_peers_csv, 1);
}

static bool write_all(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = send(fd, buf + off, len - off, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += (size_t)n;
    }
    return true;
}

static bool read_exact(int fd, uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = recv(fd, buf + off, len - off, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += (size_t)n;
    }
    return true;
}

static bool send_relay_frame(uint8_t msg_type, const uint8_t *payload, uint16_t len) {
    pthread_mutex_lock(&g_send_mu);
    int fd = g_relay_fd;
    if (fd < 0) {
        pthread_mutex_unlock(&g_send_mu);
        return false;
    }
    uint8_t hdr[3];
    hdr[0] = msg_type;
    hdr[1] = (uint8_t)((len >> 8) & 0xFF);
    hdr[2] = (uint8_t)(len & 0xFF);

    bool ok = write_all(fd, hdr, 3);
    if (ok && len > 0 && payload != NULL) {
        ok = write_all(fd, payload, len);
    }
    pthread_mutex_unlock(&g_send_mu);
    return ok;
}

static void wake_local_udp_port(uint16_t dst_port_host) {
    if (dst_port_host == 0) return;
    if (g_wake_tx_fd < 0) {
        g_wake_tx_fd = socket(AF_INET, SOCK_DGRAM, 0);
    }
    if (g_wake_tx_fd < 0) return;
    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_len = sizeof(dst);
    dst.sin_family = AF_INET;
    dst.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    dst.sin_port = htons(dst_port_host);
    (void)sendto(g_wake_tx_fd, WAKE_MAGIC, sizeof(WAKE_MAGIC), 0, (struct sockaddr *)&dst, sizeof(dst));
}

static void enqueue_inbound_udp(uint32_t src_ip_be, uint16_t src_port_be, uint16_t dst_port_host, const uint8_t *data, uint16_t len) {
    uint8_t *copy = (uint8_t *)malloc(len > 0 ? len : 1);
    if (!copy) return;
    if (len > 0) memcpy(copy, data, len);

    pthread_mutex_lock(&g_queue_mu);
    if (g_q_count >= MAX_INBOUND_QUEUE) {
        free(g_in_queue[0].data);
        memmove(&g_in_queue[0], &g_in_queue[1], sizeof(MiaoPacket) * (MAX_INBOUND_QUEUE - 1));
        g_q_count = MAX_INBOUND_QUEUE - 1;
    }
    MiaoPacket *pkt = &g_in_queue[g_q_count++];
    pkt->src_ip_be = src_ip_be;
    pkt->src_port_be = src_port_be;
    pkt->dst_port_host = dst_port_host;
    pkt->len = len;
    pkt->data = copy;
    pthread_mutex_unlock(&g_queue_mu);

    wake_local_udp_port(dst_port_host);
}

static bool dequeue_inbound_udp_for_port(uint16_t local_port_host, MiaoPacket *out) {
    if (local_port_host == 0) return false;
    pthread_mutex_lock(&g_queue_mu);
    for (int i = 0; i < g_q_count; i++) {
        if (g_in_queue[i].dst_port_host == local_port_host) {
            *out = g_in_queue[i];
            if (i < g_q_count - 1) {
                memmove(&g_in_queue[i], &g_in_queue[i + 1], sizeof(MiaoPacket) * (g_q_count - 1 - i));
            }
            g_q_count--;
            pthread_mutex_unlock(&g_queue_mu);
            return true;
        }
    }
    pthread_mutex_unlock(&g_queue_mu);
    return false;
}

static void clear_inbound_queue(void) {
    pthread_mutex_lock(&g_queue_mu);
    for (int i = 0; i < g_q_count; i++) {
        free(g_in_queue[i].data);
    }
    g_q_count = 0;
    pthread_mutex_unlock(&g_queue_mu);
}

static uint16_t ensure_udp_local_port(int fd) {
    if (fd < 0 || fd >= MAX_TRACKED_FDS) return 0;

    pthread_mutex_lock(&g_sock_mu);
    if (g_socks[fd].tracked && g_socks[fd].local_port_host != 0) {
        uint16_t p = g_socks[fd].local_port_host;
        pthread_mutex_unlock(&g_sock_mu);
        return p;
    }
    pthread_mutex_unlock(&g_sock_mu);

    struct sockaddr_in sin;
    socklen_t slen = sizeof(sin);
    memset(&sin, 0, sizeof(sin));
    if (getsockname(fd, (struct sockaddr *)&sin, &slen) == 0 && sin.sin_family == AF_INET && sin.sin_port != 0) {
        uint16_t p = ntohs(sin.sin_port);
        pthread_mutex_lock(&g_sock_mu);
        g_socks[fd].tracked = true;
        g_socks[fd].is_ipv4_udp = true;
        g_socks[fd].local_port_host = p;
        pthread_mutex_unlock(&g_sock_mu);
        return p;
    }

    // Auto-bind ephemeral port on 0.0.0.0 so incoming replies can wake this fd via 127.0.0.1:port
    memset(&sin, 0, sizeof(sin));
    sin.sin_len = sizeof(sin);
    sin.sin_family = AF_INET;
    sin.sin_addr.s_addr = htonl(INADDR_ANY);
    sin.sin_port = 0;
    if (bind(fd, (struct sockaddr *)&sin, sizeof(sin)) == 0) {
        slen = sizeof(sin);
        if (getsockname(fd, (struct sockaddr *)&sin, &slen) == 0 && sin.sin_port != 0) {
            uint16_t p = ntohs(sin.sin_port);
            pthread_mutex_lock(&g_sock_mu);
            g_socks[fd].tracked = true;
            g_socks[fd].is_ipv4_udp = true;
            g_socks[fd].local_port_host = p;
            pthread_mutex_unlock(&g_sock_mu);
            return p;
        }
    }
    return 0;
}

static bool is_tracked_udp_fd(int fd) {
    if (fd < 0 || fd >= MAX_TRACKED_FDS) return false;
    pthread_mutex_lock(&g_sock_mu);
    bool ok = g_socks[fd].tracked && g_socks[fd].is_ipv4_udp;
    pthread_mutex_unlock(&g_sock_mu);
    return ok;
}

static void drain_wake_packet_nonblock(int fd) {
    uint8_t tmp[16];
    struct sockaddr_in from;
    socklen_t fromlen = sizeof(from);
    ssize_t n = recvfrom(fd, tmp, sizeof(tmp), MSG_DONTWAIT | MSG_PEEK, (struct sockaddr *)&from, &fromlen);
    if (n == (ssize_t)sizeof(WAKE_MAGIC) &&
        from.sin_family == AF_INET &&
        from.sin_addr.s_addr == htonl(INADDR_LOOPBACK) &&
        memcmp(tmp, WAKE_MAGIC, sizeof(WAKE_MAGIC)) == 0) {
        fromlen = sizeof(from);
        (void)recvfrom(fd, tmp, sizeof(tmp), MSG_DONTWAIT, (struct sockaddr *)&from, &fromlen);
    }
}

// ============================================================================
// Relay Background Thread (TCP_NODELAY + Auto-Reconnect + Ping)
// ============================================================================
static int connect_tcp_timeout(const char *host, uint16_t port, int timeout_ms) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;

    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));

    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) fcntl(fd, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_len = sizeof(addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    if (inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
        close(fd);
        return -1;
    }

    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    if (rc < 0 && errno != EINPROGRESS) {
        close(fd);
        return -1;
    }
    if (rc < 0) {
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, timeout_ms);
        if (pr <= 0) {
            close(fd);
            return -1;
        }
        int err = 0;
        socklen_t elen = sizeof(err);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &elen) < 0 || err != 0) {
            close(fd);
            return -1;
        }
    }

    if (flags >= 0) fcntl(fd, F_SETFL, flags & ~O_NONBLOCK);
    struct timeval tv;
    tv.tv_sec = 8;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    return fd;
}

static void close_relay_fd(void) {
    pthread_mutex_lock(&g_send_mu);
    if (g_relay_fd >= 0) {
        shutdown(g_relay_fd, SHUT_RDWR);
        close(g_relay_fd);
        g_relay_fd = -1;
    }
    pthread_mutex_unlock(&g_send_mu);
}

static void *miao_relay_thread_main(void *arg) {
    (void)arg;
    uint8_t *rx_buf = (uint8_t *)malloc(MAX_UDP_PAYLOAD + 32);
    if (!rx_buf) return NULL;

    while (1) {
        if (!g_enabled) {
            g_connected = false;
            g_connecting = false;
            g_ping_ms = -1;
            pthread_mutex_lock(&g_state_mu);
            g_assigned_ip_be = 0;
            g_peer_count = 0;
            g_peers_csv[0] = '\0';
            pthread_mutex_unlock(&g_state_mu);
            clear_inbound_queue();
            close_relay_fd();
            usleep(250000);
            continue;
        }

        uint32_t my_gen = g_config_gen;
        char room_copy[40];
        pthread_mutex_lock(&g_state_mu);
        strlcpy(room_copy, g_room_code, sizeof(room_copy));
        pthread_mutex_unlock(&g_state_mu);

        g_connecting = true;
        g_connected = false;

        int fd = connect_tcp_timeout(MIAO_SERVER_HOST, MIAO_PORT_PRIMARY, 4000);
        if (fd < 0 && g_enabled && g_config_gen == my_gen) {
            fd = connect_tcp_timeout(MIAO_SERVER_HOST, MIAO_PORT_FALLBACK, 4000);
        }
        if (fd < 0) {
            g_connecting = false;
            g_ping_ms = -1;
            usleep(1500000);
            continue;
        }

        pthread_mutex_lock(&g_send_mu);
        g_relay_fd = fd;
        pthread_mutex_unlock(&g_send_mu);

        size_t rlen = strlen(room_copy);
        if (rlen == 0) {
            strlcpy(room_copy, "LOBBY", sizeof(room_copy));
            rlen = 5;
        }
        if (!send_relay_frame(MSG_JOIN, (const uint8_t *)room_copy, (uint16_t)rlen)) {
            close_relay_fd();
            g_connecting = false;
            usleep(1000000);
            continue;
        }

        uint64_t last_ping_sent = 0;
        bool alive = true;

        while (alive && g_enabled && g_config_gen == my_gen) {
            uint64_t now = now_us();
            uint64_t ping_interval = g_in_game ? 15000000ULL : 4000000ULL;
            if (g_connected && (now - last_ping_sent >= ping_interval)) {
                uint64_t ts = now;
                uint8_t ts_bytes[8];
                for (int i = 0; i < 8; i++) ts_bytes[i] = (uint8_t)((ts >> (56 - i * 8)) & 0xFF);
                if (!send_relay_frame(MSG_PING, ts_bytes, 8)) {
                    alive = false;
                    break;
                }
                last_ping_sent = now;
            }

            struct pollfd pfd;
            pfd.fd = fd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            int pr = poll(&pfd, 1, 500);
            if (pr < 0) {
                if (errno == EINTR) continue;
                alive = false;
                break;
            }
            if (pr == 0) continue;
            if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
                alive = false;
                break;
            }

            uint8_t hdr[3];
            if (!read_exact(fd, hdr, 3)) {
                alive = false;
                break;
            }
            uint8_t mtype = hdr[0];
            uint16_t mlen = (uint16_t)((hdr[1] << 8) | hdr[2]);
            if (mlen > MAX_UDP_PAYLOAD) {
                alive = false;
                break;
            }
            if (mlen > 0 && !read_exact(fd, rx_buf, mlen)) {
                alive = false;
                break;
            }

            if (mtype == MSG_WELCOME && mlen >= 5) {
                uint32_t my_ip_be;
                memcpy(&my_ip_be, rx_buf, 4);
                int cnt = rx_buf[4];
                if (cnt > MAX_PEERS) cnt = MAX_PEERS;
                if (5 + cnt * 4 > mlen) cnt = (mlen - 5) / 4;

                pthread_mutex_lock(&g_state_mu);
                g_assigned_ip_be = my_ip_be;
                g_peer_count = cnt;
                for (int i = 0; i < cnt; i++) {
                    memcpy(&g_peers_be[i], rx_buf + 5 + i * 4, 4);
                }
                rebuild_peers_csv_locked();
                pthread_mutex_unlock(&g_state_mu);

                g_connecting = false;
                g_connected = true;
                last_ping_sent = 0;
                fprintf(stderr, "[MiaoOnline] Connected room=%s assigned=10.77.0.%u peers=%d\n",
                        room_copy, (unsigned)(ntohl(my_ip_be) & 0xFFu), cnt);
            } else if (mtype == MSG_PEER_UPDATE && mlen >= 1) {
                int cnt = rx_buf[0];
                if (cnt > MAX_PEERS) cnt = MAX_PEERS;
                if (1 + cnt * 4 > mlen) cnt = (mlen - 1) / 4;

                pthread_mutex_lock(&g_state_mu);
                g_peer_count = cnt;
                for (int i = 0; i < cnt; i++) {
                    memcpy(&g_peers_be[i], rx_buf + 1 + i * 4, 4);
                }
                rebuild_peers_csv_locked();
                pthread_mutex_unlock(&g_state_mu);
            } else if (mtype == MSG_PONG && mlen == 8) {
                uint64_t sent_ts = 0;
                for (int i = 0; i < 8; i++) sent_ts = (sent_ts << 8) | rx_buf[i];
                uint64_t rtt_us = now_us() - sent_ts;
                int ms = (int)(rtt_us / 1000ULL);
                if (ms < 1) ms = 1;
                if (ms > 9999) ms = 9999;
                g_ping_ms = ms;
            } else if (mtype == MSG_UDP_PACKET && mlen >= 8) {
                uint32_t src_ip_be;
                uint16_t src_port_be;
                uint16_t dst_port_be;
                memcpy(&src_ip_be, rx_buf, 4);
                memcpy(&src_port_be, rx_buf + 4, 2);
                memcpy(&dst_port_be, rx_buf + 6, 2);
                uint16_t dst_port_host = ntohs(dst_port_be);
                enqueue_inbound_udp(src_ip_be, src_port_be, dst_port_host, rx_buf + 8, (uint16_t)(mlen - 8));
            }
        }

        g_connected = false;
        g_connecting = false;
        close_relay_fd();
        if (g_enabled && g_config_gen == my_gen) {
            usleep(1200000);
        }
    }

    free(rx_buf);
    return NULL;
}

static void miao_apply_config(bool enabled, const char *room_code) {
    pthread_mutex_lock(&g_state_mu);
    g_enabled = enabled;
    if (room_code && room_code[0]) {
        strlcpy(g_room_code, room_code, sizeof(g_room_code));
    } else {
        strlcpy(g_room_code, "LOBBY", sizeof(g_room_code));
    }
    g_config_gen++;
    if (enabled) {
        setenv("DM_NETWORK", "lan", 1);
    }
    pthread_mutex_unlock(&g_state_mu);
    close_relay_fd();
}

// ============================================================================
// POSIX Socket & Interface Interposers (Apple Official DYLD_INTERPOSE)
// ============================================================================
#define DYLD_INTERPOSE(_replacement, _replacee) \
    __attribute__((used)) static struct { \
        const void *replacement; \
        const void *replacee; \
    } _interpose_##_replacee __attribute__((section("__DATA,__interpose"))) = { \
        (const void *)(unsigned long)&_replacement, \
        (const void *)(unsigned long)&_replacee \
    };

static int miao_socket(int domain, int type, int protocol) {
    int fd = socket(domain, type, protocol);
    if (fd >= 0 && fd < MAX_TRACKED_FDS) {
        pthread_mutex_lock(&g_sock_mu);
        memset(&g_socks[fd], 0, sizeof(g_socks[fd]));
        if (domain == AF_INET && type == SOCK_DGRAM) {
            g_socks[fd].tracked = true;
            g_socks[fd].is_ipv4_udp = true;
        }
        pthread_mutex_unlock(&g_sock_mu);
    }
    return fd;
}

static int miao_close(int fd) {
    if (fd >= 0 && fd < MAX_TRACKED_FDS) {
        pthread_mutex_lock(&g_sock_mu);
        memset(&g_socks[fd], 0, sizeof(g_socks[fd]));
        pthread_mutex_unlock(&g_sock_mu);
    }
    return close(fd);
}

static int miao_bind(int fd, const struct sockaddr *addr, socklen_t addrlen) {
    int rc = bind(fd, addr, addrlen);
    if (rc == 0 && fd >= 0 && fd < MAX_TRACKED_FDS && addr && addr->sa_family == AF_INET) {
        struct sockaddr_in sin;
        socklen_t slen = sizeof(sin);
        memset(&sin, 0, sizeof(sin));
        if (getsockname(fd, (struct sockaddr *)&sin, &slen) == 0 && sin.sin_family == AF_INET) {
            pthread_mutex_lock(&g_sock_mu);
            if (g_socks[fd].tracked) {
                g_socks[fd].local_port_host = ntohs(sin.sin_port);
            }
            pthread_mutex_unlock(&g_sock_mu);
        }
    }
    return rc;
}

static int miao_connect(int fd, const struct sockaddr *addr, socklen_t addrlen) {
    if (t_hook_depth == 0 && addr && addr->sa_family == AF_INET && is_tracked_udp_fd(fd)) {
        const struct sockaddr_in *sin = (const struct sockaddr_in *)addr;
        if (should_tunnel_dst_be(sin->sin_addr.s_addr)) {
            t_hook_depth++;
            ensure_udp_local_port(fd);
            pthread_mutex_lock(&g_sock_mu);
            g_socks[fd].virt_connected = true;
            g_socks[fd].virt_peer_ip_be = sin->sin_addr.s_addr;
            g_socks[fd].virt_peer_port_be = sin->sin_port;
            pthread_mutex_unlock(&g_sock_mu);
            t_hook_depth--;
            return 0;
        }
    }
    return connect(fd, addr, addrlen);
}

static int miao_getpeername(int fd, struct sockaddr *addr, socklen_t *addrlen) {
    if (fd >= 0 && fd < MAX_TRACKED_FDS && addr && addrlen && *addrlen >= sizeof(struct sockaddr_in)) {
        pthread_mutex_lock(&g_sock_mu);
        if (g_socks[fd].tracked && g_socks[fd].virt_connected) {
            struct sockaddr_in *sin = (struct sockaddr_in *)addr;
            memset(sin, 0, sizeof(*sin));
            sin->sin_len = sizeof(*sin);
            sin->sin_family = AF_INET;
            sin->sin_addr.s_addr = g_socks[fd].virt_peer_ip_be;
            sin->sin_port = g_socks[fd].virt_peer_port_be;
            *addrlen = sizeof(*sin);
            pthread_mutex_unlock(&g_sock_mu);
            return 0;
        }
        pthread_mutex_unlock(&g_sock_mu);
    }
    return getpeername(fd, addr, addrlen);
}

static bool send_virtual_udp(int fd, uint32_t dst_ip_be, uint16_t dst_port_be, const uint8_t *buf, size_t len) {
    if (len > MAX_UDP_PAYLOAD - 8) return false;
    uint16_t src_port_host = ensure_udp_local_port(fd);
    uint16_t src_port_be = htons(src_port_host);

    uint8_t stack_buf[2048];
    uint8_t *pkt = (len + 8 <= sizeof(stack_buf)) ? stack_buf : (uint8_t *)malloc(len + 8);
    if (!pkt) return false;

    memcpy(pkt, &dst_ip_be, 4);
    memcpy(pkt + 4, &src_port_be, 2);
    memcpy(pkt + 6, &dst_port_be, 2);
    if (len > 0) memcpy(pkt + 8, buf, len);

    bool ok = send_relay_frame(MSG_UDP_PACKET, pkt, (uint16_t)(len + 8));
    if (pkt != stack_buf) free(pkt);
    return ok;
}

static ssize_t miao_sendto(int fd, const void *buf, size_t len, int flags, const struct sockaddr *dst_addr, socklen_t addrlen) {
    if (t_hook_depth == 0 && is_tracked_udp_fd(fd)) {
        uint32_t dst_ip_be = 0;
        uint16_t dst_port_be = 0;
        bool has_dst = false;

        if (dst_addr && dst_addr->sa_family == AF_INET) {
            const struct sockaddr_in *sin = (const struct sockaddr_in *)dst_addr;
            dst_ip_be = sin->sin_addr.s_addr;
            dst_port_be = sin->sin_port;
            has_dst = true;
        } else {
            pthread_mutex_lock(&g_sock_mu);
            if (g_socks[fd].virt_connected) {
                dst_ip_be = g_socks[fd].virt_peer_ip_be;
                dst_port_be = g_socks[fd].virt_peer_port_be;
                has_dst = true;
            }
            pthread_mutex_unlock(&g_sock_mu);
        }

        if (has_dst && should_tunnel_dst_be(dst_ip_be)) {
            t_hook_depth++;
            bool ok = send_virtual_udp(fd, dst_ip_be, dst_port_be, (const uint8_t *)buf, len);
            t_hook_depth--;
            if (ok) return (ssize_t)len;
            errno = EHOSTUNREACH;
            return -1;
        }
    }
    return sendto(fd, buf, len, flags, dst_addr, addrlen);
}

static ssize_t miao_send(int fd, const void *buf, size_t len, int flags) {
    if (t_hook_depth == 0 && is_tracked_udp_fd(fd)) {
        pthread_mutex_lock(&g_sock_mu);
        bool vc = g_socks[fd].virt_connected;
        uint32_t ip = g_socks[fd].virt_peer_ip_be;
        uint16_t port = g_socks[fd].virt_peer_port_be;
        pthread_mutex_unlock(&g_sock_mu);
        if (vc && should_tunnel_dst_be(ip)) {
            t_hook_depth++;
            bool ok = send_virtual_udp(fd, ip, port, (const uint8_t *)buf, len);
            t_hook_depth--;
            if (ok) return (ssize_t)len;
            errno = EHOSTUNREACH;
            return -1;
        }
    }
    return send(fd, buf, len, flags);
}

static ssize_t miao_sendmsg(int fd, const struct msghdr *msg, int flags) {
    if (t_hook_depth == 0 && msg && is_tracked_udp_fd(fd)) {
        uint32_t dst_ip_be = 0;
        uint16_t dst_port_be = 0;
        bool has_dst = false;

        if (msg->msg_name && msg->msg_namelen >= sizeof(struct sockaddr_in)) {
            const struct sockaddr_in *sin = (const struct sockaddr_in *)msg->msg_name;
            if (sin->sin_family == AF_INET) {
                dst_ip_be = sin->sin_addr.s_addr;
                dst_port_be = sin->sin_port;
                has_dst = true;
            }
        } else {
            pthread_mutex_lock(&g_sock_mu);
            if (g_socks[fd].virt_connected) {
                dst_ip_be = g_socks[fd].virt_peer_ip_be;
                dst_port_be = g_socks[fd].virt_peer_port_be;
                has_dst = true;
            }
            pthread_mutex_unlock(&g_sock_mu);
        }

        if (has_dst && should_tunnel_dst_be(dst_ip_be)) {
            size_t total = 0;
            for (int i = 0; i < msg->msg_iovlen; i++) total += msg->msg_iov[i].iov_len;
            uint8_t stack_buf[2048];
            uint8_t *flat = (total <= sizeof(stack_buf)) ? stack_buf : (uint8_t *)malloc(total > 0 ? total : 1);
            if (!flat) {
                errno = ENOMEM;
                return -1;
            }
            size_t off = 0;
            for (int i = 0; i < msg->msg_iovlen; i++) {
                memcpy(flat + off, msg->msg_iov[i].iov_base, msg->msg_iov[i].iov_len);
                off += msg->msg_iov[i].iov_len;
            }
            t_hook_depth++;
            bool ok = send_virtual_udp(fd, dst_ip_be, dst_port_be, flat, total);
            t_hook_depth--;
            if (flat != stack_buf) free(flat);
            if (ok) return (ssize_t)total;
            errno = EHOSTUNREACH;
            return -1;
        }
    }
    return sendmsg(fd, msg, flags);
}

static bool fill_virtual_recv_into_iov(MiaoPacket *pkt, struct iovec *iov, int iovlen, size_t *out_copied) {
    size_t rem = pkt->len;
    size_t src_off = 0;
    for (int i = 0; i < iovlen && rem > 0; i++) {
        size_t take = (iov[i].iov_len < rem) ? iov[i].iov_len : rem;
        if (take > 0) {
            memcpy(iov[i].iov_base, pkt->data + src_off, take);
            src_off += take;
            rem -= take;
        }
    }
    *out_copied = src_off;
    return true;
}

static ssize_t miao_recvfrom(int fd, void *buf, size_t len, int flags, struct sockaddr *src_addr, socklen_t *addrlen) {
    if (t_hook_depth == 0 && g_enabled && is_tracked_udp_fd(fd)) {
        t_hook_depth++;
        uint16_t lport = 0;
        pthread_mutex_lock(&g_sock_mu);
        lport = g_socks[fd].local_port_host;
        pthread_mutex_unlock(&g_sock_mu);

        for (int attempt = 0; attempt < 8; attempt++) {
            MiaoPacket pkt;
            if (lport != 0 && dequeue_inbound_udp_for_port(lport, &pkt)) {
                drain_wake_packet_nonblock(fd);
                size_t take = (pkt.len < len) ? pkt.len : len;
                if (take > 0) memcpy(buf, pkt.data, take);
                if (src_addr && addrlen && *addrlen >= sizeof(struct sockaddr_in)) {
                    struct sockaddr_in *sin = (struct sockaddr_in *)src_addr;
                    memset(sin, 0, sizeof(*sin));
                    sin->sin_len = sizeof(*sin);
                    sin->sin_family = AF_INET;
                    sin->sin_addr.s_addr = pkt.src_ip_be;
                    sin->sin_port = pkt.src_port_be;
                    *addrlen = sizeof(*sin);
                }
                free(pkt.data);
                t_hook_depth--;
                return (ssize_t)take;
            }

            struct sockaddr_in tmp_from;
            socklen_t tmp_len = sizeof(tmp_from);
            ssize_t n = recvfrom(fd, buf, len, flags, (struct sockaddr *)&tmp_from, &tmp_len);
            if (n == (ssize_t)sizeof(WAKE_MAGIC) &&
                tmp_from.sin_family == AF_INET &&
                tmp_from.sin_addr.s_addr == htonl(INADDR_LOOPBACK) &&
                memcmp(buf, WAKE_MAGIC, sizeof(WAKE_MAGIC)) == 0) {
                continue;
            }
            if (n >= 0 && src_addr && addrlen) {
                socklen_t copy_len = (*addrlen < tmp_len) ? *addrlen : tmp_len;
                memcpy(src_addr, &tmp_from, copy_len);
                *addrlen = tmp_len;
            }
            t_hook_depth--;
            return n;
        }
        t_hook_depth--;
        errno = EAGAIN;
        return -1;
    }
    return recvfrom(fd, buf, len, flags, src_addr, addrlen);
}

static ssize_t miao_recv(int fd, void *buf, size_t len, int flags) {
    if (t_hook_depth == 0 && g_enabled && is_tracked_udp_fd(fd)) {
        return miao_recvfrom(fd, buf, len, flags, NULL, NULL);
    }
    return recv(fd, buf, len, flags);
}

static ssize_t miao_recvmsg(int fd, struct msghdr *msg, int flags) {
    if (t_hook_depth == 0 && g_enabled && msg && is_tracked_udp_fd(fd)) {
        t_hook_depth++;
        uint16_t lport = 0;
        pthread_mutex_lock(&g_sock_mu);
        lport = g_socks[fd].local_port_host;
        pthread_mutex_unlock(&g_sock_mu);

        for (int attempt = 0; attempt < 8; attempt++) {
            MiaoPacket pkt;
            if (lport != 0 && dequeue_inbound_udp_for_port(lport, &pkt)) {
                drain_wake_packet_nonblock(fd);
                size_t copied = 0;
                fill_virtual_recv_into_iov(&pkt, msg->msg_iov, msg->msg_iovlen, &copied);
                if (msg->msg_name && msg->msg_namelen >= sizeof(struct sockaddr_in)) {
                    struct sockaddr_in *sin = (struct sockaddr_in *)msg->msg_name;
                    memset(sin, 0, sizeof(*sin));
                    sin->sin_len = sizeof(*sin);
                    sin->sin_family = AF_INET;
                    sin->sin_addr.s_addr = pkt.src_ip_be;
                    sin->sin_port = pkt.src_port_be;
                    msg->msg_namelen = sizeof(*sin);
                }
                if (msg->msg_control && msg->msg_controllen >= CMSG_SPACE(sizeof(struct in_pktinfo))) {
                    struct cmsghdr *cmsg = CMSG_FIRSTHDR(msg);
                    if (cmsg) {
                        cmsg->cmsg_level = IPPROTO_IP;
                        cmsg->cmsg_type = IP_PKTINFO;
                        cmsg->cmsg_len = CMSG_LEN(sizeof(struct in_pktinfo));
                        struct in_pktinfo *pi = (struct in_pktinfo *)CMSG_DATA(cmsg);
                        memset(pi, 0, sizeof(*pi));
                        pi->ipi_ifindex = MIAO_VIRTUAL_IFINDEX;
                        pi->ipi_spec_dst.s_addr = g_assigned_ip_be;
                        pi->ipi_addr.s_addr = g_assigned_ip_be;
                        msg->msg_controllen = CMSG_SPACE(sizeof(struct in_pktinfo));
                    }
                } else {
                    msg->msg_controllen = 0;
                }
                msg->msg_flags = 0;
                free(pkt.data);
                t_hook_depth--;
                return (ssize_t)copied;
            }

            uint8_t peek_buf[8];
            struct sockaddr_in peek_from;
            socklen_t peek_len = sizeof(peek_from);
            ssize_t pn = recvfrom(fd, peek_buf, sizeof(peek_buf), MSG_DONTWAIT | MSG_PEEK,
                                  (struct sockaddr *)&peek_from, &peek_len);
            if (pn == (ssize_t)sizeof(WAKE_MAGIC) &&
                peek_from.sin_family == AF_INET &&
                peek_from.sin_addr.s_addr == htonl(INADDR_LOOPBACK) &&
                memcmp(peek_buf, WAKE_MAGIC, sizeof(WAKE_MAGIC)) == 0) {
                peek_len = sizeof(peek_from);
                (void)recvfrom(fd, peek_buf, sizeof(peek_buf), MSG_DONTWAIT,
                               (struct sockaddr *)&peek_from, &peek_len);
                continue;
            }

            ssize_t n = recvmsg(fd, msg, flags);
            if (n == (ssize_t)sizeof(WAKE_MAGIC) &&
                msg->msg_iovlen > 0 && msg->msg_iov[0].iov_len >= sizeof(WAKE_MAGIC) &&
                memcmp(msg->msg_iov[0].iov_base, WAKE_MAGIC, sizeof(WAKE_MAGIC)) == 0) {
                if (msg->msg_name && msg->msg_namelen >= sizeof(struct sockaddr_in)) {
                    struct sockaddr_in *sin = (struct sockaddr_in *)msg->msg_name;
                    if (sin->sin_family == AF_INET && sin->sin_addr.s_addr == htonl(INADDR_LOOPBACK)) {
                        continue;
                    }
                }
            }
            t_hook_depth--;
            return n;
        }
        t_hook_depth--;
        errno = EAGAIN;
        return -1;
    }
    return recvmsg(fd, msg, flags);
}

static int miao_getifaddrs(struct ifaddrs **ifap) {
    int rc = getifaddrs(ifap);
    if (rc != 0 || !ifap) return rc;

    if (g_enabled && g_connected && g_assigned_ip_be != 0) {
        MiaoSynthIfNode *node = (MiaoSynthIfNode *)calloc(1, sizeof(MiaoSynthIfNode));
        if (node) {
            strlcpy(node->name, "utun99", sizeof(node->name));

            node->addr.sin_len = sizeof(struct sockaddr_in);
            node->addr.sin_family = AF_INET;
            node->addr.sin_addr.s_addr = g_assigned_ip_be;

            node->mask.sin_len = sizeof(struct sockaddr_in);
            node->mask.sin_family = AF_INET;
            node->mask.sin_addr.s_addr = htonl(0xFFFFFF00u);

            node->bcast.sin_len = sizeof(struct sockaddr_in);
            node->bcast.sin_family = AF_INET;
            node->bcast.sin_addr.s_addr = htonl((ntohl(g_assigned_ip_be) & 0xFFFFFF00u) | 0xFFu);

            node->ifa.ifa_next = *ifap;
            node->ifa.ifa_name = node->name;
            node->ifa.ifa_flags = IFF_UP | IFF_BROADCAST | IFF_RUNNING | IFF_MULTICAST;
            node->ifa.ifa_addr = (struct sockaddr *)&node->addr;
            node->ifa.ifa_netmask = (struct sockaddr *)&node->mask;
            node->ifa.ifa_dstaddr = (struct sockaddr *)&node->bcast;
            node->real_head = *ifap;

            pthread_mutex_lock(&g_if_mu);
            node->alloc_next = g_synth_allocs;
            g_synth_allocs = node;
            pthread_mutex_unlock(&g_if_mu);

            *ifap = &node->ifa;
        }
    }
    return rc;
}

static void miao_freeifaddrs(struct ifaddrs *ifa) {
    if (!ifa) return;
    struct ifaddrs *real_head = ifa;
    MiaoSynthIfNode *to_free = NULL;

    pthread_mutex_lock(&g_if_mu);
    MiaoSynthIfNode **pp = &g_synth_allocs;
    while (*pp) {
        if (&((*pp)->ifa) == ifa) {
            to_free = *pp;
            real_head = to_free->real_head;
            *pp = to_free->alloc_next;
            break;
        }
        pp = &((*pp)->alloc_next);
    }
    pthread_mutex_unlock(&g_if_mu);

    if (to_free) free(to_free);
    if (real_head) freeifaddrs(real_head);
}

static unsigned int miao_if_nametoindex(const char *ifname) {
    if (ifname && strcmp(ifname, "utun99") == 0) {
        return MIAO_VIRTUAL_IFINDEX;
    }
    return if_nametoindex(ifname);
}

static char *miao_getenv(const char *name) {
    if (name && g_enabled) {
        if (strcmp(name, "DM_NETWORK") == 0) {
            return (char *)"lan";
        }
        if (strcmp(name, "DM_LAN_PEERS") == 0) {
            static char peers_ret[512];
            pthread_mutex_lock(&g_state_mu);
            strlcpy(peers_ret, g_peers_csv, sizeof(peers_ret));
            pthread_mutex_unlock(&g_state_mu);
            return peers_ret;
        }
    }
    return getenv(name);
}

DYLD_INTERPOSE(miao_socket, socket)
DYLD_INTERPOSE(miao_close, close)
DYLD_INTERPOSE(miao_bind, bind)
DYLD_INTERPOSE(miao_connect, connect)
DYLD_INTERPOSE(miao_getpeername, getpeername)
DYLD_INTERPOSE(miao_sendto, sendto)
DYLD_INTERPOSE(miao_send, send)
DYLD_INTERPOSE(miao_sendmsg, sendmsg)
DYLD_INTERPOSE(miao_recvfrom, recvfrom)
DYLD_INTERPOSE(miao_recv, recv)
DYLD_INTERPOSE(miao_recvmsg, recvmsg)
DYLD_INTERPOSE(miao_getifaddrs, getifaddrs)
DYLD_INTERPOSE(miao_freeifaddrs, freeifaddrs)
DYLD_INTERPOSE(miao_if_nametoindex, if_nametoindex)
DYLD_INTERPOSE(miao_getenv, getenv)

// ============================================================================
// UIKit Pastel-Pink Glass UI ("PlayOnline" Button + Modal Sheet)
// ============================================================================
static UIColor *MiaoPink(CGFloat alpha) {
    return [UIColor colorWithRed:1.0 green:0.64 blue:0.80 alpha:alpha];
}

static UIWindow *MiaoFindKeyWindow(void) {
    for (UIScene *scene in UIApplication.sharedApplication.connectedScenes) {
        if (scene.activationState != UISceneActivationStateForegroundActive) continue;
        if (![scene isKindOfClass:[UIWindowScene class]]) continue;
        UIWindowScene *ws = (UIWindowScene *)scene;
        for (UIWindow *w in ws.windows) {
            if (w.isKeyWindow && !w.hidden) return w;
        }
        if (ws.windows.firstObject) return ws.windows.firstObject;
    }
    return nil;
}

static bool MiaoDetectGameRunningInView(UIView *v) {
    if (!v || v.hidden || v.alpha < 0.01) return false;
    NSString *cls = NSStringFromClass([v class]);
    if ([v.layer isKindOfClass:[CAMetalLayer class]]) {
        if (v.bounds.size.width > 200 && v.bounds.size.height > 200) return true;
    }
    if ([cls containsString:@"DmMetal"] ||
        [cls containsString:@"DmGame"] ||
        [cls containsString:@"DmPad"] ||
        [cls containsString:@"MTKView"]) {
        if (v.bounds.size.width > 120 && v.bounds.size.height > 120) return true;
    }
    for (UIView *sub in v.subviews) {
        if (MiaoDetectGameRunningInView(sub)) return true;
    }
    return false;
}

@interface MiaoOnlineUIController : NSObject <UITextFieldDelegate>
@property (nonatomic, strong) UIButton *launcherButton;
@property (nonatomic, strong) UIView *statusDot;
@property (nonatomic, strong) UILabel *btnTitleLabel;
@property (nonatomic, strong) UILabel *btnSubLabel;

@property (nonatomic, strong) UIView *modalBackdrop;
@property (nonatomic, strong) UIView *modalCard;
@property (nonatomic, strong) UISwitch *serverSwitch;
@property (nonatomic, strong) UISegmentedControl *roomModeSegment;
@property (nonatomic, strong) UIView *privateRoomRow;
@property (nonatomic, strong) UITextField *roomCodeField;
@property (nonatomic, strong) UIButton *roomCopyButton;
@property (nonatomic, strong) UIView *modalStatusDot;
@property (nonatomic, strong) UILabel *modalStatusLabel;
@property (nonatomic, strong) UILabel *modalIpLabel;
@property (nonatomic, strong) NSTimer *pollTimer;
@end

@implementation MiaoOnlineUIController

+ (instancetype)shared {
    static MiaoOnlineUIController *inst = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        inst = [[MiaoOnlineUIController alloc] init];
    });
    return inst;
}

- (void)loadSavedConfig {
    NSUserDefaults *ud = [NSUserDefaults standardUserDefaults];
    BOOL enabled = [ud boolForKey:kPrefEnabled];
    BOOL isPrivate = [ud boolForKey:kPrefModePrivate];
    NSString *savedCode = [ud stringForKey:kPrefRoomCode];
    if (!savedCode || savedCode.length == 0) {
        savedCode = [NSString stringWithFormat:@"%04u", arc4random_uniform(9000) + 1000];
        [ud setObject:savedCode forKey:kPrefRoomCode];
    }
    NSString *effectiveRoom = isPrivate ? savedCode : @"LOBBY";
    miao_apply_config(enabled, effectiveRoom.UTF8String);
}

- (void)start {
    [self loadSavedConfig];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.25 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [self ensurePollTimer];
    });
}

- (void)ensurePollTimer {
    if (self.pollTimer) return;
    self.pollTimer = [NSTimer scheduledTimerWithTimeInterval:0.5
                                                      target:self
                                                    selector:@selector(onTick)
                                                    userInfo:nil
                                                     repeats:YES];
}

- (void)onTick {
    UIWindow *win = MiaoFindKeyWindow();
    if (!win) return;

    bool running = MiaoDetectGameRunningInView(win);
    g_in_game = running;

    if (running) {
        if (self.launcherButton) self.launcherButton.hidden = YES;
        if (self.modalBackdrop) [self dismissModal];
        return;
    }

    [self ensureLauncherButtonInWindow:win];
    [self layoutLauncherButtonInWindow:win];
    self.launcherButton.hidden = NO;
    [self refreshStatusLabels];
}

- (void)ensureLauncherButtonInWindow:(UIWindow *)win {
    if (!self.launcherButton) {
        UIButton *btn = [UIButton buttonWithType:UIButtonTypeCustom];
        btn.backgroundColor = [UIColor colorWithRed:0.15 green:0.11 blue:0.15 alpha:0.90];
        btn.layer.cornerRadius = 18.0;
        btn.layer.borderWidth = 1.2;
        btn.layer.borderColor = MiaoPink(0.55).CGColor;
        btn.layer.shadowColor = [UIColor blackColor].CGColor;
        btn.layer.shadowOpacity = 0.35;
        btn.layer.shadowRadius = 8.0;
        btn.layer.shadowOffset = CGSizeMake(0, 3);
        [btn addTarget:self action:@selector(openModal) forControlEvents:UIControlEventTouchUpInside];

        UIView *dot = [[UIView alloc] initWithFrame:CGRectMake(14, 15, 9, 9)];
        dot.layer.cornerRadius = 4.5;
        dot.userInteractionEnabled = NO;
        [btn addSubview:dot];
        self.statusDot = dot;

        UILabel *title = [[UILabel alloc] initWithFrame:CGRectMake(30, 5, 134, 18)];
        title.font = [UIFont systemFontOfSize:13.5 weight:UIFontWeightSemibold];
        title.textColor = [UIColor whiteColor];
        title.text = @"🌐 PlayOnline";
        title.userInteractionEnabled = NO;
        [btn addSubview:title];
        self.btnTitleLabel = title;

        UILabel *sub = [[UILabel alloc] initWithFrame:CGRectMake(30, 22, 134, 14)];
        sub.font = [UIFont systemFontOfSize:10.5 weight:UIFontWeightMedium];
        sub.textColor = MiaoPink(0.90);
        sub.text = @"Server MiaoVN · Tắt";
        sub.userInteractionEnabled = NO;
        [btn addSubview:sub];
        self.btnSubLabel = sub;

        self.launcherButton = btn;
    }

    if (self.launcherButton.superview != win) {
        [win addSubview:self.launcherButton];
    }
    if (!self.modalBackdrop) {
        [win bringSubviewToFront:self.launcherButton];
    }
}

- (void)layoutLauncherButtonInWindow:(UIWindow *)win {
    CGSize sz = win.bounds.size;
    UIEdgeInsets safe = win.safeAreaInsets;
    CGFloat bw = 172.0;
    CGFloat bh = 40.0;

    if (sz.width > sz.height && sz.width >= 700.0) {
        CGFloat cx = sz.width * 0.165;
        CGFloat y = sz.height * 0.655;
        self.launcherButton.frame = CGRectMake(round(cx - bw * 0.5), round(y), bw, bh);
    } else {
        CGFloat x = MAX(14.0, safe.left + 12.0);
        CGFloat y = sz.height - safe.bottom - bh - 14.0;
        self.launcherButton.frame = CGRectMake(x, y, bw, bh);
    }
}

- (void)refreshStatusLabels {
    BOOL en = g_enabled;
    BOOL conn = g_connected;
    BOOL conning = g_connecting;
    int ping = g_ping_ms;

    uint32_t ip_be = 0;
    int pcnt = 0;
    char room[40];
    pthread_mutex_lock(&g_state_mu);
    ip_be = g_assigned_ip_be;
    pcnt = g_peer_count;
    strlcpy(room, g_room_code, sizeof(room));
    pthread_mutex_unlock(&g_state_mu);

    UIColor *dotColor;
    NSString *btnSub;
    NSString *modalStatus;
    NSString *modalIp;

    if (!en) {
        dotColor = [UIColor systemGrayColor];
        btnSub = @"Server MiaoVN · Tắt";
        modalStatus = @"Chưa bật • Chơi Offline / LAN Wi-Fi bình thường";
        modalIp = @"Bật Server MiaoVN để kết nối phòng Online";
    } else if (conn) {
        dotColor = [UIColor colorWithRed:0.25 green:0.90 blue:0.48 alpha:1.0];
        if (ping > 0) {
            btnSub = [NSString stringWithFormat:@"MiaoVN · %dms · %d ng", ping, pcnt + 1];
            modalStatus = [NSString stringWithFormat:@"Đã nối Server MiaoVN • Ping %d ms • %d người trong phòng", ping, pcnt + 1];
        } else {
            btnSub = [NSString stringWithFormat:@"MiaoVN · %d người", pcnt + 1];
            modalStatus = [NSString stringWithFormat:@"Đã nối Server MiaoVN • %d người trong phòng", pcnt + 1];
        }
        struct in_addr a;
        a.s_addr = ip_be;
        char ipstr[INET_ADDRSTRLEN] = "10.77.0.?";
        inet_ntop(AF_INET, &a, ipstr, sizeof(ipstr));
        modalIp = [NSString stringWithFormat:@"Phòng: %s  •  IP ảo: %s", room, ipstr];
    } else if (conning) {
        dotColor = [UIColor systemYellowColor];
        btnSub = @"Đang nối MiaoVN...";
        modalStatus = @"Đang kết nối Server MiaoVN...";
        modalIp = [NSString stringWithFormat:@"Phòng: %s  •  180.93.118.253", room];
    } else {
        dotColor = [UIColor systemOrangeColor];
        btnSub = @"Đang tự nối lại...";
        modalStatus = @"Mất kết nối — đang tự nối lại Server MiaoVN...";
        modalIp = [NSString stringWithFormat:@"Phòng: %s", room];
    }

    self.statusDot.backgroundColor = dotColor;
    self.btnSubLabel.text = btnSub;
    if (self.modalStatusDot) self.modalStatusDot.backgroundColor = dotColor;
    if (self.modalStatusLabel) self.modalStatusLabel.text = modalStatus;
    if (self.modalIpLabel) self.modalIpLabel.text = modalIp;
}

- (void)openModal {
    UIWindow *win = MiaoFindKeyWindow();
    if (!win || self.modalBackdrop) return;

    NSUserDefaults *ud = [NSUserDefaults standardUserDefaults];
    BOOL enabled = [ud boolForKey:kPrefEnabled];
    BOOL isPrivate = [ud boolForKey:kPrefModePrivate];
    NSString *savedCode = [ud stringForKey:kPrefRoomCode] ?: @"8888";

    UIView *backdrop = [[UIView alloc] initWithFrame:win.bounds];
    backdrop.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
    backdrop.backgroundColor = [UIColor colorWithWhite:0.0 alpha:0.62];

    UITapGestureRecognizer *tapBg = [[UITapGestureRecognizer alloc] initWithTarget:self action:@selector(onBackdropTap:)];
    tapBg.cancelsTouchesInView = NO;
    [backdrop addGestureRecognizer:tapBg];

    CGFloat cw = MIN(360.0, win.bounds.size.width - 32.0);
    CGFloat ch = isPrivate ? 365.0 : 312.0;
    UIView *card = [[UIView alloc] initWithFrame:CGRectMake(round((win.bounds.size.width - cw) * 0.5),
                                                            round((win.bounds.size.height - ch) * 0.5),
                                                            cw, ch)];
    card.backgroundColor = [UIColor colorWithRed:0.13 green:0.10 blue:0.14 alpha:0.96];
    card.layer.cornerRadius = 22.0;
    card.layer.borderWidth = 1.3;
    card.layer.borderColor = MiaoPink(0.50).CGColor;
    card.layer.shadowColor = [UIColor blackColor].CGColor;
    card.layer.shadowOpacity = 0.5;
    card.layer.shadowRadius = 20.0;
    [backdrop addSubview:card];

    CGFloat pad = 18.0;
    CGFloat innerW = cw - pad * 2;
    CGFloat y = 16.0;

    UILabel *hdr = [[UILabel alloc] initWithFrame:CGRectMake(pad, y, innerW, 24)];
    hdr.text = @"🌐 PlayOnline";
    hdr.font = [UIFont systemFontOfSize:19 weight:UIFontWeightBold];
    hdr.textColor = [UIColor whiteColor];
    [card addSubview:hdr];
    y += 26.0;

    UILabel *subHdr = [[UILabel alloc] initWithFrame:CGRectMake(pad, y, innerW, 16)];
    subHdr.text = @"Kết nối trực tiếp không cần ZeroTier";
    subHdr.font = [UIFont systemFontOfSize:12 weight:UIFontWeightRegular];
    subHdr.textColor = MiaoPink(0.85);
    [card addSubview:subHdr];
    y += 24.0;

    UIView *swRow = [[UIView alloc] initWithFrame:CGRectMake(pad, y, innerW, 46)];
    swRow.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.06];
    swRow.layer.cornerRadius = 12.0;

    UILabel *swLbl = [[UILabel alloc] initWithFrame:CGRectMake(14, 0, innerW - 80, 46)];
    swLbl.text = @"Server MiaoVN";
    swLbl.font = [UIFont systemFontOfSize:15 weight:UIFontWeightSemibold];
    swLbl.textColor = [UIColor whiteColor];
    [swRow addSubview:swLbl];

    UISwitch *sw = [[UISwitch alloc] init];
    sw.on = enabled;
    sw.onTintColor = MiaoPink(1.0);
    sw.center = CGPointMake(innerW - 38, 23);
    [sw addTarget:self action:@selector(onConfigChanged) forControlEvents:UIControlEventValueChanged];
    [swRow addSubview:sw];
    self.serverSwitch = sw;

    [card addSubview:swRow];
    y += 56.0;

    UISegmentedControl *seg = [[UISegmentedControl alloc] initWithItems:@[@"Sảnh Chung", @"Phòng Riêng"]];
    seg.frame = CGRectMake(pad, y, innerW, 34);
    seg.selectedSegmentIndex = isPrivate ? 1 : 0;
    seg.selectedSegmentTintColor = MiaoPink(0.85);
    [seg setTitleTextAttributes:@{NSForegroundColorAttributeName: [UIColor whiteColor]} forState:UIControlStateNormal];
    [seg setTitleTextAttributes:@{NSForegroundColorAttributeName: [UIColor blackColor]} forState:UIControlStateSelected];
    [seg addTarget:self action:@selector(onRoomModeChanged) forControlEvents:UIControlEventValueChanged];
    [card addSubview:seg];
    self.roomModeSegment = seg;
    y += 44.0;

    UIView *privRow = [[UIView alloc] initWithFrame:CGRectMake(pad, y, innerW, 42)];
    privRow.hidden = !isPrivate;

    UITextField *tf = [[UITextField alloc] initWithFrame:CGRectMake(0, 0, innerW - 134, 40)];
    tf.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.09];
    tf.textColor = [UIColor whiteColor];
    tf.font = [UIFont monospacedSystemFontOfSize:16 weight:UIFontWeightBold];
    tf.textAlignment = NSTextAlignmentCenter;
    tf.layer.cornerRadius = 10.0;
    tf.layer.borderWidth = 1.0;
    tf.layer.borderColor = MiaoPink(0.45).CGColor;
    tf.placeholder = @"Mã phòng";
    tf.text = savedCode;
    tf.autocapitalizationType = UITextAutocapitalizationTypeAllCharacters;
    tf.autocorrectionType = UITextAutocorrectionTypeNo;
    tf.returnKeyType = UIReturnKeyDone;
    tf.delegate = self;
    [tf addTarget:self action:@selector(onRoomCodeEdited) forControlEvents:UIControlEventEditingDidEnd];
    [privRow addSubview:tf];
    self.roomCodeField = tf;

    UIButton *genBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    genBtn.frame = CGRectMake(innerW - 126, 0, 62, 40);
    genBtn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.10];
    genBtn.layer.cornerRadius = 10.0;
    [genBtn setTitle:@"Tạo mã" forState:UIControlStateNormal];
    [genBtn setTitleColor:MiaoPink(1.0) forState:UIControlStateNormal];
    genBtn.titleLabel.font = [UIFont systemFontOfSize:12.5 weight:UIFontWeightSemibold];
    [genBtn addTarget:self action:@selector(onGenerateRoomCode) forControlEvents:UIControlEventTouchUpInside];
    [privRow addSubview:genBtn];

    UIButton *copyBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    copyBtn.frame = CGRectMake(innerW - 58, 0, 58, 40);
    copyBtn.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.10];
    copyBtn.layer.cornerRadius = 10.0;
    [copyBtn setTitle:@"Copy" forState:UIControlStateNormal];
    [copyBtn setTitleColor:[UIColor whiteColor] forState:UIControlStateNormal];
    copyBtn.titleLabel.font = [UIFont systemFontOfSize:12.5 weight:UIFontWeightSemibold];
    [copyBtn addTarget:self action:@selector(onCopyRoomCode) forControlEvents:UIControlEventTouchUpInside];
    [privRow addSubview:copyBtn];
    self.roomCopyButton = copyBtn;

    [card addSubview:privRow];
    self.privateRoomRow = privRow;

    if (isPrivate) y += 52.0;

    UIView *stBox = [[UIView alloc] initWithFrame:CGRectMake(pad, y, innerW, 56)];
    stBox.tag = 9001;
    stBox.backgroundColor = [UIColor colorWithWhite:1.0 alpha:0.05];
    stBox.layer.cornerRadius = 12.0;

    UIView *mdot = [[UIView alloc] initWithFrame:CGRectMake(12, 13, 9, 9)];
    mdot.layer.cornerRadius = 4.5;
    [stBox addSubview:mdot];
    self.modalStatusDot = mdot;

    UILabel *mlbl = [[UILabel alloc] initWithFrame:CGRectMake(28, 8, innerW - 38, 20)];
    mlbl.font = [UIFont systemFontOfSize:12.5 weight:UIFontWeightSemibold];
    mlbl.textColor = [UIColor whiteColor];
    mlbl.adjustsFontSizeToFitWidth = YES;
    mlbl.minimumScaleFactor = 0.8;
    [stBox addSubview:mlbl];
    self.modalStatusLabel = mlbl;

    UILabel *iplbl = [[UILabel alloc] initWithFrame:CGRectMake(28, 30, innerW - 38, 18)];
    iplbl.font = [UIFont monospacedSystemFontOfSize:11 weight:UIFontWeightRegular];
    iplbl.textColor = [UIColor colorWithWhite:0.78 alpha:1.0];
    [stBox addSubview:iplbl];
    self.modalIpLabel = iplbl;

    [card addSubview:stBox];
    y += 64.0;

    UILabel *hint = [[UILabel alloc] initWithFrame:CGRectMake(pad, y, innerW, 34)];
    hint.tag = 9002;
    hint.text = @"Vào game → Local Seasons để tạo/vào phòng.\n2 máy nên để cùng 60 FPS và khác User (User 1 / User 2).";
    hint.font = [UIFont systemFontOfSize:11.0 weight:UIFontWeightRegular];
    hint.textColor = [UIColor colorWithWhite:0.72 alpha:1.0];
    hint.numberOfLines = 2;
    [card addSubview:hint];
    y += 42.0;

    UIButton *doneBtn = [UIButton buttonWithType:UIButtonTypeSystem];
    doneBtn.tag = 9003;
    doneBtn.frame = CGRectMake(pad, y, innerW, 42);
    doneBtn.backgroundColor = MiaoPink(0.92);
    doneBtn.layer.cornerRadius = 12.0;
    [doneBtn setTitle:@"Xong" forState:UIControlStateNormal];
    [doneBtn setTitleColor:[UIColor blackColor] forState:UIControlStateNormal];
    doneBtn.titleLabel.font = [UIFont systemFontOfSize:15 weight:UIFontWeightBold];
    [doneBtn addTarget:self action:@selector(dismissModal) forControlEvents:UIControlEventTouchUpInside];
    [card addSubview:doneBtn];

    self.modalBackdrop = backdrop;
    self.modalCard = card;
    [win addSubview:backdrop];
    [self refreshStatusLabels];
}

- (void)relayoutModalForPrivate:(BOOL)isPrivate {
    if (!self.modalCard || !self.modalBackdrop) return;
    CGSize wsz = self.modalBackdrop.bounds.size;
    CGFloat cw = self.modalCard.frame.size.width;
    CGFloat ch = isPrivate ? 365.0 : 312.0;
    CGFloat pad = 18.0;
    CGFloat innerW = cw - pad * 2;
    CGFloat y = 16.0 + 26.0 + 24.0 + 56.0 + 44.0;

    self.privateRoomRow.hidden = !isPrivate;
    if (isPrivate) y += 52.0;

    UIView *stBox = [self.modalCard viewWithTag:9001];
    UIView *hint = [self.modalCard viewWithTag:9002];
    UIView *done = [self.modalCard viewWithTag:9003];

    [UIView animateWithDuration:0.18 animations:^{
        self.modalCard.frame = CGRectMake(round((wsz.width - cw) * 0.5),
                                          round((wsz.height - ch) * 0.5),
                                          cw, ch);
        stBox.frame = CGRectMake(pad, y, innerW, 56);
        hint.frame = CGRectMake(pad, y + 64.0, innerW, 34);
        done.frame = CGRectMake(pad, y + 106.0, innerW, 42);
    }];
}

- (void)onBackdropTap:(UITapGestureRecognizer *)gr {
    CGPoint pt = [gr locationInView:self.modalCard];
    if (!CGRectContainsPoint(self.modalCard.bounds, pt)) {
        [self dismissModal];
    } else {
        [self.modalCard endEditing:YES];
    }
}

- (void)onRoomModeChanged {
    BOOL isPrivate = (self.roomModeSegment.selectedSegmentIndex == 1);
    [self relayoutModalForPrivate:isPrivate];
    [self onConfigChanged];
}

- (void)onRoomCodeEdited {
    NSString *raw = [self.roomCodeField.text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]].uppercaseString;
    if (raw.length == 0) raw = @"8888";
    if (raw.length > 16) raw = [raw substringToIndex:16];
    self.roomCodeField.text = raw;
    [self onConfigChanged];
}

- (void)onGenerateRoomCode {
    NSString *code = [NSString stringWithFormat:@"%04u", arc4random_uniform(9000) + 1000];
    self.roomCodeField.text = code;
    [self onConfigChanged];
}

- (void)onCopyRoomCode {
    NSString *code = self.roomCodeField.text.length > 0 ? self.roomCodeField.text : @"8888";
    [UIPasteboard generalPasteboard].string = code;
    [self.roomCopyButton setTitle:@"Đã copy" forState:UIControlStateNormal];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.2 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [self.roomCopyButton setTitle:@"Copy" forState:UIControlStateNormal];
    });
}

- (void)onConfigChanged {
    BOOL enabled = self.serverSwitch.on;
    BOOL isPrivate = (self.roomModeSegment.selectedSegmentIndex == 1);
    NSString *code = [self.roomCodeField.text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]].uppercaseString;
    if (code.length == 0) code = @"8888";
    if (code.length > 16) code = [code substringToIndex:16];

    NSUserDefaults *ud = [NSUserDefaults standardUserDefaults];
    [ud setBool:enabled forKey:kPrefEnabled];
    [ud setBool:isPrivate forKey:kPrefModePrivate];
    [ud setObject:code forKey:kPrefRoomCode];
    [ud synchronize];

    NSString *effectiveRoom = isPrivate ? code : @"LOBBY";
    miao_apply_config(enabled, effectiveRoom.UTF8String);
    [self refreshStatusLabels];
}

- (BOOL)textFieldShouldReturn:(UITextField *)textField {
    [textField resignFirstResponder];
    [self onRoomCodeEdited];
    return YES;
}

- (void)dismissModal {
    [self.modalCard endEditing:YES];
    if (self.modalBackdrop) {
        [self onConfigChanged];
        [self.modalBackdrop removeFromSuperview];
        self.modalBackdrop = nil;
        self.modalCard = nil;
        self.serverSwitch = nil;
        self.roomModeSegment = nil;
        self.privateRoomRow = nil;
        self.roomCodeField = nil;
        self.roomCopyButton = nil;
        self.modalStatusDot = nil;
        self.modalStatusLabel = nil;
        self.modalIpLabel = nil;
    }
}

@end

// ============================================================================
// Library Constructor
// ============================================================================
__attribute__((constructor))
static void miao_online_ctor(void) {
    pthread_t th;
    if (pthread_create(&th, NULL, miao_relay_thread_main, NULL) == 0) {
        pthread_detach(th);
    }
    dispatch_async(dispatch_get_main_queue(), ^{
        [[MiaoOnlineUIController shared] start];
    });
    fprintf(stderr, "[MiaoOnline] Loaded v1.0 (Server MiaoVN: %s:%u)\n",
            MIAO_SERVER_HOST, (unsigned)MIAO_PORT_PRIMARY);
}
