package process

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/FangcunMount/component-base/pkg/log"
	"github.com/FangcunMount/component-base/pkg/logger"
	"github.com/FangcunMount/component-base/pkg/processruntime"
	"github.com/FangcunMount/component-base/pkg/shutdown"
	"github.com/FangcunMount/qs-server/internal/apiserver/shutdownreceipt"
)

type resourceLifecycleDeps struct {
	closePublisher func() error
	closeDatabase  func() error
}

type containerLifecycleDeps struct {
	stopAdmission    func()
	containerCleanup func() error
	stopAuthzSync    func() error
}

type transportLifecycleDeps struct {
	drainHTTP func() error
	closeHTTP func()
	closeGRPC func()
}

type runtimeLifecycleDeps struct {
	lifecycle processruntime.Lifecycle
}

type processLifecycleDeps struct {
	resource  resourceLifecycleDeps
	container containerLifecycleDeps
	transport transportLifecycleDeps
	runtime   runtimeLifecycleDeps
}

type preparedServerTransports struct {
	runHTTP func() error
	runGRPC func() error
}

type preparedServerRunDeps struct {
	shutdown      *processShutdown
	startShutdown func() error

	transports preparedServerTransports
}

func (s *server) registerShutdownCallback(deps processLifecycleDeps) {
	closer := newProcessShutdown(deps)
	s.shutdown = closer
	s.gs.AddShutdownCallback(shutdown.ShutdownFunc(func(string) error {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		if err := closer.Close(ctx); err != nil {
			return err
		}
		log.Info("🏗️  Hexagonal Architecture server shutdown complete")
		return nil
	}))
}

func buildLifecycleDeps(resources resourceOutput, containerOutput containerOutput, integrationOutput integrationOutput, transportOutput transportOutput, runtimeOutput runtimeOutput) processLifecycleDeps {
	var deps processLifecycleDeps

	if resources.handles.dbManager != nil {
		deps.resource.closeDatabase = resources.handles.dbManager.Close
	}
	if resources.messaging.closePublisher != nil {
		deps.resource.closePublisher = resources.messaging.closePublisher
	}
	if containerOutput.container != nil {
		deps.container.stopAdmission = containerOutput.container.StopEventAdmission
		deps.container.containerCleanup = func() error {
			// The process coordinator bounds caller waiting and retains this work.
			return containerOutput.container.CleanupContext(context.Background())
		}
	}
	if integrationOutput.authzVersionSubscriber != nil {
		deps.container.stopAuthzSync = func() error {
			integrationOutput.authzVersionSubscriber.Stop()
			return integrationOutput.authzVersionSubscriber.Close()
		}
	}
	if transportOutput.httpServer != nil {
		if containerOutput.container != nil && containerOutput.container.HasTransactionOwners() {
			deps.transport.drainHTTP = func() error { return transportOutput.httpServer.CloseContext(context.Background()) }
		} else {
			deps.transport.closeHTTP = transportOutput.httpServer.Close
		}
	}
	if transportOutput.grpcServer != nil {
		deps.transport.closeGRPC = transportOutput.grpcServer.Close
	}
	deps.runtime.lifecycle = runtimeOutput.lifecycle

	return deps
}

func runPrepareRunShutdownHooks(lifecycle processruntime.Lifecycle) error {
	var failures []error
	lifecycle.Run(func(name string, err error) {
		log.Errorf("Failed to run shutdown hook %q: %v", name, err)
		failures = append(failures, err)
	})
	return errors.Join(failures...)
}

func runProcessLifecycleDeps(deps processLifecycleDeps) error {
	if deps.container.stopAdmission != nil {
		deps.container.stopAdmission()
	}
	// Stop accepting new work and wait for in-flight transports before closing
	// the database or Provider/container resources they still need to persist a
	// terminal result. In particular, gRPC GracefulStop must complete before the
	// AI Prompt evaluation commit path loses its dependencies.
	if deps.transport.drainHTTP != nil {
		log.Info("Draining API server HTTP transports...")
		if err := deps.transport.drainHTTP(); err != nil {
			return err
		}
	} else if deps.transport.closeHTTP != nil {
		log.Info("Draining API server HTTP transports...")
		deps.transport.closeHTTP()
	}
	if deps.transport.closeGRPC != nil {
		log.Info("Draining API server gRPC transports...")
		deps.transport.closeGRPC()
	}
	if deps.container.stopAuthzSync != nil {
		if err := deps.container.stopAuthzSync(); err != nil {
			log.Errorf("Failed to close IAM authz version subscriber: %v", err)
			return err
		}
	}
	if deps.container.containerCleanup != nil {
		err := deps.container.containerCleanup()
		shutdownreceipt.Stage("container_cleanup", err)
		if err != nil {
			log.Errorw("API shutdown stage", "stage", "container_cleanup", "result", "failed", "error", err)
			// A failed drain is not proof that dependency users stopped. Preserve
			// host pools and return the actual error, including incomplete shutdown.
			return err
		}
	}
	// The container first stops relays and drains standard Outbox publishes.
	// The direct event publisher closes next.
	if deps.resource.closePublisher != nil {
		err := deps.resource.closePublisher()
		shutdownreceipt.Stage("publisher", err)
		if err != nil {
			log.Errorw("API shutdown stage", "stage", "publisher", "result", "failed", "error", err)
			return err
		}
	}
	if deps.resource.closeDatabase != nil {
		if err := deps.resource.closeDatabase(); err != nil {
			log.Errorf("Failed to close database connections: %v", err)
			return err
		}
	}
	return nil
}

func (s *server) fatalPrepareRun(action string, err error) {
	detail := "unknown error"
	if err != nil {
		detail = fmt.Sprintf("%-v", err)
	}
	logger.L(context.Background()).Errorw("Failed to prepare api server",
		"component", "apiserver",
		"action", action,
		"error", detail,
	)
	log.Fatalf("Failed to %s: %s", action, detail)
}

func (s preparedServer) buildPreparedServerRunDeps() preparedServerRunDeps {
	var deps preparedServerRunDeps
	deps.shutdown = s.shutdown
	if s.startShutdown != nil {
		deps.startShutdown = s.startShutdown
	}

	if s.httpServer != nil {
		deps.transports.runHTTP = s.httpServer.Run
	}
	if s.grpcServer != nil {
		deps.transports.runGRPC = s.grpcServer.Run
	}
	return deps
}

func runPreparedServer(deps preparedServerRunDeps) error {

	if deps.startShutdown != nil {
		if err := deps.startShutdown(); err != nil {
			log.Fatalf("start shutdown manager failed: %s", err.Error())
		}
	}

	if deps.transports.runHTTP != nil {
		log.Info("🚀 Starting Hexagonal Architecture HTTP REST API server...")
	}
	if deps.transports.runGRPC != nil {
		log.Info("🚀 Starting Hexagonal Architecture GRPC server...")
	}
	runErr := (processruntime.RunGroup{
		Services: []processruntime.ServiceRunner{
			{
				Name: "http",
				Run:  deps.transports.runHTTP,
			},
			{
				Name: "grpc",
				Run:  deps.transports.runGRPC,
			},
		},
	}).Run()
	if deps.shutdown != nil {
		if !deps.shutdown.requested.Load() && runErr == nil {
			runErr = errors.New("required transport exited before shutdown")
		}
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		runErr = errors.Join(runErr, deps.shutdown.Close(ctx))
	}
	if runErr != nil {
		log.Errorf("Failed to run prepared server: %v", runErr)
	}
	return runErr
}

// Run 运行 API 服务器
func (s preparedServer) Run() error {
	return runPreparedServer(s.buildPreparedServerRunDeps())
}
