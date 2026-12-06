// Optional uptime page for the bot. Serves the static site and proxies the
// bot's status API, caching the profile (pushname + picture) for a while.
package main

import (
	"embed"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
)

//go:embed static
var staticFiles embed.FS

type server struct {
	botURL string
	client *http.Client
	ttl    time.Duration

	mu        sync.Mutex
	profile   []byte
	profileAt time.Time
}

func main() {
	addr := env("ADDR", ":8090")
	botURL := strings.TrimRight(env("BOT_STATUS_URL", "http://127.0.0.1:8080"), "/")
	ttl, err := time.ParseDuration(env("PROFILE_CACHE_TTL", "5m"))
	if err != nil {
		log.Fatalf("bad PROFILE_CACHE_TTL: %v", err)
	}

	srv := &server{
		botURL: botURL,
		client: &http.Client{Timeout: 10 * time.Second},
		ttl:    ttl,
	}

	web, err := fs.Sub(staticFiles, "static")
	if err != nil {
		log.Fatal(err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/api/status", srv.statusHandler)
	mux.HandleFunc("/api/profile", srv.profileHandler)
	mux.HandleFunc("/health", srv.healthHandler)
	mux.Handle("/", noCacheHTML(http.FileServer(http.FS(web))))

	log.Printf("Uptime page on %s, bot status API at %s", addr, botURL)
	log.Fatal(http.ListenAndServe(addr, mux))
}

func env(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

// noCacheHTML keeps the shell fresh, since the page is just one small file.
func noCacheHTML(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		next.ServeHTTP(w, r)
	})
}

func (s *server) fetch(path string) ([]byte, int, error) {
	resp, err := s.client.Get(s.botURL + path)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	return body, resp.StatusCode, err
}

// proxy passes a bot response through, falling back to a JSON error.
func (s *server) proxy(w http.ResponseWriter, path string) {
	body, status, err := s.fetch(path)
	if err != nil || status < 200 || status >= 300 {
		if status == http.StatusServiceUnavailable {
			writeJSON(w, status, []byte(`{"ok":false,"error":"bot not connected"}`))
			return
		}
		if err != nil {
			log.Printf("GET %s: %v", path, err)
		}
		writeJSON(w, http.StatusBadGateway, []byte(`{"ok":false,"error":"bot status API unreachable"}`))
		return
	}
	writeJSON(w, status, body)
}

func (s *server) statusHandler(w http.ResponseWriter, _ *http.Request) {
	s.proxy(w, "/status")
}

func (s *server) healthHandler(w http.ResponseWriter, _ *http.Request) {
	body, status, err := s.fetch("/health")
	if err != nil {
		writeJSON(w, http.StatusBadGateway, []byte(`{"status":"unreachable"}`))
		return
	}
	writeJSON(w, status, body)
}

// profile hits WhatsApp at most once per TTL, and serves the last good copy
// if the bot can't produce a fresh one.
func (s *server) profileHandler(w http.ResponseWriter, _ *http.Request) {
	if fresh, cached := s.cachedProfile(); cached {
		w.Header().Set("X-Cache", "hit")
		writeJSON(w, http.StatusOK, fresh)
		return
	}

	body, status, err := s.fetch("/profile")
	if err == nil && status == http.StatusOK {
		s.mu.Lock()
		s.profile, s.profileAt = body, time.Now()
		s.mu.Unlock()
		w.Header().Set("X-Cache", "miss")
		writeJSON(w, http.StatusOK, body)
		return
	}

	if stale, ok := s.lastProfile(); ok {
		log.Printf("serving stale profile: status %d, err %v", status, err)
		w.Header().Set("X-Cache", "stale")
		writeJSON(w, http.StatusOK, stale)
		return
	}
	writeJSON(w, http.StatusBadGateway, []byte(`{"error":"no profile available"}`))
}

func (s *server) cachedProfile() ([]byte, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.profile != nil && time.Since(s.profileAt) < s.ttl {
		return s.profile, true
	}
	return nil, false
}

func (s *server) lastProfile() ([]byte, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.profile, s.profile != nil
}

func writeJSON(w http.ResponseWriter, status int, body []byte) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	w.Write(body)
}
