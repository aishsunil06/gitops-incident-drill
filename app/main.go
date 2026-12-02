// checkout-api is the service the drill breaks on purpose.
//
// It is deliberately small. The subject of the experiment is the recovery
// path -- how an incident is detected and how it is reverted -- not the
// application, so the application only has to be realistic in the ways that
// matter to that: it must expose health that a probe reads, metrics an alert
// rule can fire on, and a few switches that break it in the ways real
// deployments break.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/rand"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// Build-time identity, so the drill can tell which revision is actually serving.
var version = "dev"

type faults struct {
	mu sync.RWMutex
	// errorRate is the share of /checkout calls answered 500.
	errorRate float64
	// latency is added to every /checkout call.
	latency time.Duration
	// unready flips the readiness probe without killing the process, which is
	// how a dependency outage usually presents.
	unready bool
}

func (f *faults) snapshot() (float64, time.Duration, bool) {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return f.errorRate, f.latency, f.unready
}

// inventoryClient is the downstream checkout depends on. It exists so the
// drill has a dependency to break by name rather than by flag: pointing
// INVENTORY_HOST at a name CoreDNS cannot resolve produces a real NXDOMAIN on
// the real cluster resolver, which is a failure mode no error-rate switch
// reproduces. Resolution failure and connection failure are counted
// separately, because they look identical in a 5xx rate and completely
// different in a postmortem.
type inventoryClient struct {
	host string
	http *http.Client
}

type depResult struct {
	ok      bool
	dnsFail bool
	err     error
}

func (c *inventoryClient) reserve(ctx context.Context) depResult {
	if c.host == "" {
		return depResult{ok: true}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://"+c.host+"/reserve", nil)
	if err != nil {
		return depResult{err: err}
	}
	res, err := c.http.Do(req)
	if err != nil {
		var dnsErr *net.DNSError
		return depResult{dnsFail: errors.As(err, &dnsErr), err: err}
	}
	defer res.Body.Close()
	io.Copy(io.Discard, res.Body)
	if res.StatusCode >= 500 {
		return depResult{err: fmt.Errorf("inventory %d", res.StatusCode)}
	}
	return depResult{ok: true}
}

type metrics struct {
	requests  atomic.Int64
	errors    atomic.Int64
	depErrors atomic.Int64
	dnsErrors atomic.Int64
	// latencyBucketsMs are cumulative counts for a Prometheus histogram.
	buckets   []float64
	bucketHit []atomic.Int64
	sumMs     atomic.Int64
}

func newMetrics() *metrics {
	b := []float64{5, 10, 25, 50, 100, 250, 500, 1000, 2500}
	return &metrics{buckets: b, bucketHit: make([]atomic.Int64, len(b))}
}

func (m *metrics) observe(ms float64, failed bool) {
	m.requests.Add(1)
	if failed {
		m.errors.Add(1)
	}
	m.sumMs.Add(int64(ms))
	for i, ub := range m.buckets {
		if ms <= ub {
			m.bucketHit[i].Add(1)
		}
	}
}

// render writes the Prometheus text exposition format by hand. The client
// library would be one more dependency for four series, and writing it out
// keeps what the alert rules read visible in one place.
func (m *metrics) render(w http.ResponseWriter, version string) {
	reqs, errs := m.requests.Load(), m.errors.Load()
	fmt.Fprintf(w, "# HELP checkout_requests_total Checkout requests handled.\n")
	fmt.Fprintf(w, "# TYPE checkout_requests_total counter\n")
	fmt.Fprintf(w, "checkout_requests_total{version=%q} %d\n", version, reqs)
	fmt.Fprintf(w, "# HELP checkout_errors_total Checkout requests answered 5xx.\n")
	fmt.Fprintf(w, "# TYPE checkout_errors_total counter\n")
	fmt.Fprintf(w, "checkout_errors_total{version=%q} %d\n", version, errs)
	fmt.Fprintf(w, "# HELP checkout_dependency_errors_total Failed calls to the inventory dependency.\n")
	fmt.Fprintf(w, "# TYPE checkout_dependency_errors_total counter\n")
	fmt.Fprintf(w, "checkout_dependency_errors_total %d\n", m.depErrors.Load())
	fmt.Fprintf(w, "# HELP checkout_dns_errors_total Dependency calls that failed to resolve.\n")
	fmt.Fprintf(w, "# TYPE checkout_dns_errors_total counter\n")
	fmt.Fprintf(w, "checkout_dns_errors_total %d\n", m.dnsErrors.Load())
	fmt.Fprintf(w, "# HELP checkout_request_duration_ms Checkout latency.\n")
	fmt.Fprintf(w, "# TYPE checkout_request_duration_ms histogram\n")
	for i, ub := range m.buckets {
		fmt.Fprintf(w, "checkout_request_duration_ms_bucket{le=\"%g\"} %d\n", ub, m.bucketHit[i].Load())
	}
	fmt.Fprintf(w, "checkout_request_duration_ms_bucket{le=\"+Inf\"} %d\n", reqs)
	fmt.Fprintf(w, "checkout_request_duration_ms_sum %d\n", m.sumMs.Load())
	fmt.Fprintf(w, "checkout_request_duration_ms_count %d\n", reqs)
	fmt.Fprintf(w, "# HELP checkout_build_info Running revision.\n")
	fmt.Fprintf(w, "# TYPE checkout_build_info gauge\n")
	fmt.Fprintf(w, "checkout_build_info{version=%q} 1\n", version)
}

func main() {
	if v := os.Getenv("APP_VERSION"); v != "" {
		version = v
	}
	log := slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo}))

	f := &faults{}
	// Faults are also settable from the environment, so a Helm values change
	// committed to git can break the service -- which is how the GitOps arm of
	// the drill injects its incident.
	if s := os.Getenv("FAULT_ERROR_RATE"); s != "" {
		if v, err := strconv.ParseFloat(s, 64); err == nil {
			f.errorRate = v
		}
	}
	if s := os.Getenv("FAULT_LATENCY_MS"); s != "" {
		if v, err := strconv.Atoi(s); err == nil {
			f.latency = time.Duration(v) * time.Millisecond
		}
	}
	if os.Getenv("FAULT_UNREADY") == "true" {
		f.unready = true
	}

	inv := &inventoryClient{
		host: os.Getenv("INVENTORY_HOST"),
		http: &http.Client{Timeout: 1500 * time.Millisecond},
	}

	m := newMetrics()
	// Readiness follows the dependency: consecutive failures take this pod out
	// of the Service rather than leaving it to serve 5xx behind a green probe.
	var consecutiveDepFailures atomic.Int64
	rng := rand.New(rand.NewSource(time.Now().UnixNano()))
	var rngMu sync.Mutex

	mux := http.NewServeMux()

	// Liveness stays up through every fault in this drill. A fault that kills
	// the process is a different experiment: the kubelet restarts it without
	// anyone deciding anything, so there is no recovery path to time.
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		fmt.Fprintln(w, "ok")
	})

	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		if _, _, unready := f.snapshot(); unready {
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprintln(w, "fault: forced unready")
			return
		}
		if consecutiveDepFailures.Load() >= 3 {
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprintln(w, "dependency unavailable")
			return
		}
		w.WriteHeader(http.StatusOK)
		fmt.Fprintln(w, "ready")
	})

	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		m.render(w, version)
	})

	mux.HandleFunc("POST /checkout", func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		errorRate, latency, _ := f.snapshot()
		if latency > 0 {
			time.Sleep(latency)
		}
		rngMu.Lock()
		roll := rng.Float64()
		rngMu.Unlock()

		failed := roll < errorRate
		reason := "injected"

		if !failed {
			dep := inv.reserve(r.Context())
			if !dep.ok {
				failed = true
				reason = "dependency"
				m.depErrors.Add(1)
				if dep.dnsFail {
					reason = "dns"
					m.dnsErrors.Add(1)
				}
				consecutiveDepFailures.Add(1)
				log.Warn("dependency call failed", "reason", reason, "err", dep.err)
			} else {
				consecutiveDepFailures.Store(0)
			}
		}

		ms := float64(time.Since(start).Microseconds()) / 1000
		m.observe(ms, failed)

		if failed {
			w.WriteHeader(http.StatusInternalServerError)
			json.NewEncoder(w).Encode(map[string]string{
				"error": "checkout failed", "reason": reason, "version": version})
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"ok": true, "version": version})
	})

	// Imperative fault injection, for the arm of the drill that breaks the
	// cluster by hand rather than through git.
	mux.HandleFunc("POST /admin/fault", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			ErrorRate *float64 `json:"error_rate"`
			LatencyMs *int     `json:"latency_ms"`
			Unready   *bool    `json:"unready"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		f.mu.Lock()
		if body.ErrorRate != nil {
			f.errorRate = *body.ErrorRate
		}
		if body.LatencyMs != nil {
			f.latency = time.Duration(*body.LatencyMs) * time.Millisecond
		}
		if body.Unready != nil {
			f.unready = *body.Unready
		}
		e, l, u := f.errorRate, f.latency, f.unready
		f.mu.Unlock()
		log.Info("fault set", "error_rate", e, "latency_ms", l.Milliseconds(), "unready", u)
		json.NewEncoder(w).Encode(map[string]any{
			"error_rate": e, "latency_ms": l.Milliseconds(), "unready": u, "version": version,
		})
	})

	addr := ":8080"
	if p := os.Getenv("PORT"); p != "" {
		addr = ":" + p
	}
	srv := &http.Server{Addr: addr, Handler: mux, ReadHeaderTimeout: 5 * time.Second}

	go func() {
		log.Info("listening", "addr", addr, "version", version)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("serve failed", "err", err)
			os.Exit(1)
		}
	}()

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = srv.Shutdown(ctx)
	log.Info("stopped")
}
