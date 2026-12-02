// inventory is checkout-api's downstream. It does nothing interesting on
// purpose: its only job in the drill is to be a name that resolves, so that
// changing that name in git produces a genuine resolver failure.
package main

import (
	"fmt"
	"net/http"
	"os"
)

func main() {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /reserve", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintln(w, `{"reserved":true}`)
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintln(w, "ok")
	})
	addr := ":8080"
	if p := os.Getenv("PORT"); p != "" {
		addr = ":" + p
	}
	srv := &http.Server{Addr: addr, Handler: mux}
	if err := srv.ListenAndServe(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
