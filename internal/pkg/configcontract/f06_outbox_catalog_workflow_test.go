package configcontract

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
)

func TestF06OutboxCatalogIsManualAndBoundBeforeCredentials(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join(repoRoot(t), ".github/workflows/f06-outbox-catalog.yml"))
	if err != nil {
		t.Fatal(err)
	}
	var workflow struct {
		On map[string]struct {
			Inputs map[string]struct {
				Required bool `yaml:"required"`
			} `yaml:"inputs"`
		} `yaml:"on"`
		Permissions map[string]string      `yaml:"permissions"`
		Concurrency struct{ Group string } `yaml:"concurrency"`
		Jobs        map[string]struct {
			If          string
			Environment string
			Steps       []struct {
				Uses string
				Run  string
				Env  map[string]string
				With map[string]string
			}
		}
	}
	if err := yaml.Unmarshal(raw, &workflow); err != nil {
		t.Fatal(err)
	}
	dispatch := workflow.On["workflow_dispatch"]
	if len(workflow.On) != 1 || len(dispatch.Inputs) != 2 ||
		!dispatch.Inputs["review_source_sha"].Required || !dispatch.Inputs["retained_name"].Required {
		t.Fatal("F06 must have only the two required manual bindings")
	}
	if len(workflow.Jobs) != 1 || len(workflow.Permissions) != 1 || workflow.Permissions["contents"] != "read" ||
		workflow.Concurrency.Group != "qs-server-db-metadata-visibility-profile" {
		t.Fatal("F06 job isolation or permissions changed")
	}
	job := workflow.Jobs["mysql-f06-catalog-admin"]
	if job.Environment != "production" || len(job.Steps) < 3 {
		t.Fatal("missing approved environment or bounded job")
	}
	if job.If != "github.ref == 'refs/heads/main'" {
		t.Fatal("F06 production catalog job must run only from main")
	}
	gate := job.Steps[0]
	if gate.Uses != "" || gate.Env["PROFILE_REVIEW_SOURCE_SHA"] != "${{ inputs.review_source_sha }}" ||
		gate.Env["PROFILE_F06_RETAINED_NAME"] != "${{ inputs.retained_name }}" ||
		!strings.Contains(gate.Run, `"$PROFILE_REVIEW_SOURCE_SHA" == "$GITHUB_SHA"`) ||
		!strings.Contains(gate.Run, `^[0-9a-f]{40}$`) || !strings.Contains(gate.Run, `^[a-z][a-z0-9_]{0,63}$`) {
		t.Fatal("F06 binding must precede checkout")
	}
	for name := range gate.Env {
		if strings.Contains(name, "PASSWORD") || strings.Contains(name, "SSH_KEY") {
			t.Fatal("unexpected credentials before source binding")
		}
	}
	if checkout := job.Steps[1]; !strings.HasPrefix(checkout.Uses, "actions/checkout@") || checkout.With["ref"] != "${{ github.sha }}" {
		t.Fatal("F06 must use the reviewed source")
	}
	publish := job.Steps[len(job.Steps)-1]
	if publish.Env["PROFILE_OPERATION"] != "f06-catalog-admin" || publish.Env["PROFILE_DATABASE"] != "mysql" ||
		publish.Env["PROFILE_F06_RETAINED_NAME"] != "${{ inputs.retained_name }}" ||
		!strings.Contains(publish.Run, `mysql-metadata-profile-ssh.py --f06-catalog`) {
		t.Fatal("F06 must use the isolated catalog transport")
	}
}
