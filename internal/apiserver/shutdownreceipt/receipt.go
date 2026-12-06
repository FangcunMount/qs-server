// Package shutdownreceipt records API shutdown outcomes independently of diagnostic logging.
package shutdownreceipt

import (
	"encoding/json"
	"os"

	"github.com/FangcunMount/component-base/pkg/log"
)

type receipt struct {
	Event    string `json:"event"`
	Stage    string `json:"stage,omitempty"`
	Resource string `json:"resource,omitempty"`
	Result   string `json:"result"`
}

// Stage records the result of an attempted shutdown stage.
func Stage(name string, err error) {
	write(receipt{Stage: name}, err)
}

// Resource records the result of closing an initialized database resource.
func Resource(name string, err error) {
	write(receipt{Resource: name}, err)
}

func write(r receipt, err error) {
	r.Event = "qs_apiserver_shutdown/v1"
	r.Result = "success"
	if err != nil {
		r.Result = "failed"
	}

	// The container runtime captures stdout even when application logs omit INFO.
	// Detailed errors stay in the diagnostic log and in the returned shutdown error.
	if writeErr := json.NewEncoder(os.Stdout).Encode(r); writeErr != nil {
		log.Errorw("Failed to write API shutdown receipt", "stage", r.Stage, "resource", r.Resource, "error", writeErr)
	}
}
