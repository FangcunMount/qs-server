package bootstrap

import (
	"context"
	"errors"
	"fmt"
	"time"

	redis "github.com/redis/go-redis/v9"
	"github.com/spf13/viper"
	"go.mongodb.org/mongo-driver/mongo"
	"gorm.io/gorm"

	"github.com/FangcunMount/component-base/pkg/database"
	"github.com/FangcunMount/component-base/pkg/logger"
	"github.com/FangcunMount/qs-server/internal/apiserver/config"
	mongo_interpretation "github.com/FangcunMount/qs-server/internal/apiserver/infra/mongo/interpretation"
	"github.com/FangcunMount/qs-server/internal/apiserver/shutdownreceipt"
	qsgormlogger "github.com/FangcunMount/qs-server/internal/pkg/gormlogger"
	"github.com/FangcunMount/qs-server/internal/pkg/migration"
	"github.com/FangcunMount/qs-server/internal/pkg/mongoconfig"
	mongo_indexes "github.com/FangcunMount/qs-server/internal/pkg/mongodb"
	options "github.com/FangcunMount/qs-server/internal/pkg/options"
	"github.com/FangcunMount/qs-server/pkg/version"
)

// DatabaseManager 数据库管理器
type DatabaseManager struct {
	registry      *database.Registry
	config        *config.Config
	redisProfiles *apiRedisProfiles
}

// NewDatabaseManager 创建数据库管理器
func NewDatabaseManager(cfg *config.Config) *DatabaseManager {
	return &DatabaseManager{
		registry: database.NewRegistry(),
		config:   cfg,
	}
}

// Initialize 初始化所有数据库连接
func (dm *DatabaseManager) Initialize() error {
	if dm.config != nil {
		if err := dm.config.ValidateTransactionStartupPolicy(); err != nil {
			return err
		}
	}
	ctx := context.Background()
	logger.L(ctx).Infow("Initializing database connections...",
		"component", "DatabaseManager",
		"action", "initialize",
	)

	// 初始化MySQL连接
	if err := dm.initMySQL(ctx); err != nil {
		return fmt.Errorf("failed to initialize MySQL: %w", err)
	}

	// 初始化Redis连接
	if err := dm.initRedis(ctx); err != nil {
		return fmt.Errorf("failed to initialize Redis: %w", err)
	}

	// 初始化MongoDB连接
	if err := dm.initMongoDB(ctx); err != nil {
		return fmt.Errorf("failed to initialize MongoDB: %w", err)
	}

	// 初始化数据库连接
	if err := dm.registry.Init(); err != nil {
		return fmt.Errorf("failed to initialize database connections: %w", err)
	}
	if dm.redisProfiles != nil {
		if err := dm.redisProfiles.Connect(); err != nil {
			return fmt.Errorf("failed to initialize redis profiles: %w", err)
		}
	}

	// 执行数据库迁移
	if err := dm.runMigrations(ctx); err != nil {
		return fmt.Errorf("failed to run database migrations: %w", err)
	}

	logger.L(ctx).Infow("All database connections initialized successfully",
		"component", "DatabaseManager",
		"action", "initialize",
		"result", "success",
	)
	return nil
}

// initMySQL 初始化MySQL连接
func (dm *DatabaseManager) initMySQL(ctx context.Context) error {
	mysqlConfig := &database.MySQLConfig{
		TLSMode: dm.config.MySQLOptions.TLSMode, TLSCAFile: dm.config.MySQLOptions.TLSCAFile,
		Host:                  dm.config.MySQLOptions.Host,
		Username:              dm.config.MySQLOptions.Username,
		Password:              dm.config.MySQLOptions.Password,
		Database:              dm.config.MySQLOptions.Database,
		MaxIdleConnections:    dm.config.MySQLOptions.MaxIdleConnections,
		MaxOpenConnections:    dm.config.MySQLOptions.MaxOpenConnections,
		MaxConnectionLifeTime: dm.config.MySQLOptions.MaxConnectionLifeTime,
		LogLevel:              dm.config.MySQLOptions.LogLevel,
		Location:              dm.config.MySQLOptions.Location,
		SessionTimeZone:       dm.config.MySQLOptions.SessionTimeZone,
		Logger: qsgormlogger.IgnoreRecordNotFound(
			logger.NewGormLogger(dm.config.MySQLOptions.LogLevel),
		),
	}

	if mysqlConfig.Host == "" {
		logger.L(ctx).Infow("MySQL host not configured, skipping MySQL initialization",
			"component", "MySQL",
			"action", "initialize",
			"result", "skipped",
		)
		return nil
	}

	logger.L(ctx).Infow("Initializing MySQL connection",
		"component", "MySQL",
		"action", "initialize",
		"host", mysqlConfig.Host,
		"database", mysqlConfig.Database,
		"max_idle_connections", mysqlConfig.MaxIdleConnections,
		"max_open_connections", mysqlConfig.MaxOpenConnections,
		"max_connection_lifetime", mysqlConfig.MaxConnectionLifeTime.String(),
	)

	mysqlConn := database.NewMySQLConnection(mysqlConfig)
	return dm.registry.Register(database.MySQL, mysqlConfig, mysqlConn)
}

// initRedis 初始化Redis连接
func (dm *DatabaseManager) initRedis(ctx context.Context) error {
	redisConfig := toDatabaseRedisConfig(dm.config.RedisOptions)
	redisProfiles := make(map[string]*database.RedisConfig)
	for name, cfg := range dm.config.RedisProfiles {
		if databaseCfg := mergeDatabaseRedisConfig(redisConfig, toDatabaseRedisConfig(cfg)); databaseCfg != nil && (databaseCfg.Host != "" || len(databaseCfg.Addrs) > 0) {
			redisProfiles[name] = databaseCfg
		}
	}

	if redisConfig == nil && len(redisProfiles) == 0 {
		logger.L(ctx).Infow("Redis host not configured, skipping Redis initialization",
			"component", "Redis",
			"action", "initialize",
			"result", "skipped",
		)
		return nil
	}

	dm.redisProfiles = newAPIRedisProfiles(redisConfig, redisProfiles)
	logger.L(ctx).Infow("Redis initialized successfully",
		"component", "Redis",
		"action", "initialize",
		"result", "success",
		"host", redisHostForLog(redisConfig),
		"port", redisPortForLog(redisConfig),
		"database", redisDatabaseForLog(redisConfig),
		"profile_count", len(redisProfiles),
	)

	return nil
}

// initMongoDB 初始化MongoDB连接
func (dm *DatabaseManager) initMongoDB(ctx context.Context) error {
	if dm.config.MongoDBOptions == nil {
		logger.L(ctx).Infow("MongoDB options not configured, skipping MongoDB initialization",
			"component", "MongoDB",
			"action", "initialize",
			"result", "skipped",
		)
		return nil
	}

	opts := dm.config.MongoDBOptions
	if opts.URL == "" && opts.Host == "" {
		logger.L(ctx).Infow("MongoDB host not configured, skipping MongoDB initialization",
			"component", "MongoDB",
			"action", "initialize",
			"result", "skipped",
		)
		return nil
	}

	mongoConfig, err := mongoconfig.Build(opts)
	if err != nil {
		return fmt.Errorf("build MongoDB connection config: %w", err)
	}
	mongoConn := database.NewMongoDBConnection(mongoConfig)
	return dm.registry.Register(database.MongoDB, mongoConfig, mongoConn)
}

// GetMySQLDB 获取MySQL数据库连接
func (dm *DatabaseManager) GetMySQLDB() (*gorm.DB, error) {
	ctx := context.Background()
	client, err := dm.registry.GetClient(database.MySQL)
	if err != nil {
		logger.L(ctx).Errorw("Failed to get MySQL client from registry",
			"component", "MySQL",
			"action", "query",
			"result", "failed",
			"error", err.Error(),
		)
		return nil, err
	}

	db, ok := client.(*gorm.DB)
	if !ok {
		return nil, fmt.Errorf("failed to cast client to *gorm.DB")
	}

	// 检查连接状态
	sqlDB, err := db.DB()
	if err != nil {
		logger.L(ctx).Errorw("Failed to get sql.DB from gorm.DB",
			"component", "MySQL",
			"action", "get_sql_db",
			"result", "failed",
			"error", err.Error(),
		)
		return nil, fmt.Errorf("failed to get sql.DB: %w", err)
	}

	if err := sqlDB.Ping(); err != nil {
		logger.L(ctx).Errorw("MySQL connection ping failed",
			"component", "MySQL",
			"action", "ping",
			"result", "failed",
			"error", err.Error(),
		)
		return nil, fmt.Errorf("mysql ping failed: %w", err)
	}

	stats := sqlDB.Stats()
	logger.L(ctx).Debugw("MySQL connection stats",
		"component", "MySQL",
		"open_connections", stats.OpenConnections,
		"in_use", stats.InUse,
		"idle", stats.Idle,
		"wait_count", stats.WaitCount,
		"max_open_connections", stats.MaxOpenConnections,
	)

	return db, nil
}

// GetRedisClient 获取Redis客户端
func (dm *DatabaseManager) GetRedisClient() (redis.UniversalClient, error) {
	return dm.GetRedisClientByProfile("")
}

// GetRedisClientByProfile 获取指定 profile 的 Redis 客户端。
// 未配置的 profile 会回退默认 Redis；已配置但不可用的 profile 会返回错误。
func (dm *DatabaseManager) GetRedisClientByProfile(profile string) (redis.UniversalClient, error) {
	if dm.redisProfiles == nil {
		return nil, fmt.Errorf("redis is not configured")
	}
	return dm.redisProfiles.GetClient(profile)
}

// GetRedisProfileStatus 返回指定 profile 当前的可用性状态。
func (dm *DatabaseManager) GetRedisProfileStatus(profile string) database.RedisProfileStatus {
	if dm == nil || dm.redisProfiles == nil {
		return database.RedisProfileStatus{
			Name:  profile,
			State: database.RedisProfileStateMissing,
		}
	}
	return dm.redisProfiles.ProfileStatus(profile)
}

// GetMongoClient 获取MongoDB客户端
func (dm *DatabaseManager) GetMongoClient() (*mongo.Client, error) {
	client, err := dm.registry.GetClient(database.MongoDB)
	if err != nil {
		return nil, err
	}

	mongoClient, ok := client.(*mongo.Client)
	if !ok {
		return nil, fmt.Errorf("failed to cast client to *mongo.Client")
	}

	return mongoClient, nil
}

// GetMongoDB 获取 MongoDB 数据库
func (dm *DatabaseManager) GetMongoDB() (*mongo.Database, error) {
	// 使用默认数据库名，后续可以从配置中读取
	client, err := dm.registry.GetClient(database.MongoDB)
	if err != nil {
		return nil, err
	}

	mongoClient, ok := client.(*mongo.Client)
	if !ok {
		return nil, fmt.Errorf("failed to cast client to *mongo.Client")
	}

	return mongoClient.Database(viper.GetString("mongodb.database")), nil
}

// HealthCheck 数据库健康检查
func (dm *DatabaseManager) HealthCheck() error {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	if err := dm.registry.HealthCheck(ctx); err != nil {
		return err
	}
	if dm.redisProfiles != nil {
		if err := dm.redisProfiles.HealthCheck(ctx); err != nil {
			return err
		}
	}
	return nil
}

// Close 关闭所有数据库连接
func (dm *DatabaseManager) Close() error {
	ctx := context.Background()
	var failures []error
	for _, kind := range []database.DatabaseType{database.MySQL, database.MongoDB, database.Redis} {
		connection, err := dm.registry.GetConnection(kind)
		if err != nil {
			continue // This store was not configured.
		}
		failures = append(failures, closeDatabaseResource(ctx, string(kind), connection.Close))
	}
	if dm.redisProfiles != nil {
		failures = append(failures, dm.redisProfiles.Close(ctx))
	}
	return errors.Join(failures...)
}

func closeDatabaseResource(ctx context.Context, resource string, closeResource func() error) error {
	log := logger.L(ctx)
	err := closeResource()
	shutdownreceipt.Resource(resource, err)
	if err != nil {
		log.Errorw("Database resource shutdown", "resource", resource, "result", "failed", "error", err)
		return fmt.Errorf("close %s: %w", resource, err)
	}
	return nil
}

// GetRegistry 获取数据库注册器（用于测试和调试）
func (dm *DatabaseManager) GetRegistry() *database.Registry {
	return dm.registry
}

func toDatabaseRedisConfig(opts *options.RedisOptions) *database.RedisConfig {
	if opts == nil {
		return nil
	}
	return &database.RedisConfig{
		Host:                  opts.Host,
		Port:                  opts.Port,
		Addrs:                 opts.Addrs,
		Username:              opts.Username,
		Password:              opts.Password,
		Database:              opts.Database,
		MaxIdle:               opts.MaxIdle,
		MaxActive:             opts.MaxActive,
		Timeout:               opts.Timeout,
		MinIdleConns:          opts.MinIdleConns,
		PoolTimeout:           opts.PoolTimeout,
		DialTimeout:           opts.DialTimeout,
		ReadTimeout:           opts.ReadTimeout,
		WriteTimeout:          opts.WriteTimeout,
		EnableCluster:         opts.EnableCluster,
		UseSSL:                opts.UseSSL,
		SSLInsecureSkipVerify: opts.SSLInsecureSkipVerify,
	}
}

func mergeDatabaseRedisConfig(base, override *database.RedisConfig) *database.RedisConfig {
	if override == nil {
		return cloneDatabaseRedisConfig(base)
	}
	if base == nil {
		return cloneDatabaseRedisConfig(override)
	}

	merged := cloneDatabaseRedisConfig(base)
	if merged == nil {
		merged = &database.RedisConfig{}
	}

	if override.Host != "" {
		merged.Host = override.Host
	}
	if override.Port != 0 {
		merged.Port = override.Port
	}
	if len(override.Addrs) > 0 {
		merged.Addrs = append([]string(nil), override.Addrs...)
	}
	if override.Username != "" {
		merged.Username = override.Username
	}
	if override.Password != "" {
		merged.Password = override.Password
	}

	// Redis DB 0 is valid, so always honor the profile DB selection.
	merged.Database = override.Database

	if override.MaxIdle != 0 {
		merged.MaxIdle = override.MaxIdle
	}
	if override.MaxActive != 0 {
		merged.MaxActive = override.MaxActive
	}
	if override.Timeout != 0 {
		merged.Timeout = override.Timeout
	}
	if override.MinIdleConns != 0 {
		merged.MinIdleConns = override.MinIdleConns
	}
	if override.PoolTimeout != 0 {
		merged.PoolTimeout = override.PoolTimeout
	}
	if override.DialTimeout != 0 {
		merged.DialTimeout = override.DialTimeout
	}
	if override.ReadTimeout != 0 {
		merged.ReadTimeout = override.ReadTimeout
	}
	if override.WriteTimeout != 0 {
		merged.WriteTimeout = override.WriteTimeout
	}
	if override.EnableCluster {
		merged.EnableCluster = true
	}
	if override.UseSSL {
		merged.UseSSL = true
	}
	if override.SSLInsecureSkipVerify {
		merged.SSLInsecureSkipVerify = true
	}

	return merged
}

func cloneDatabaseRedisConfig(cfg *database.RedisConfig) *database.RedisConfig {
	if cfg == nil {
		return nil
	}
	copyCfg := *cfg
	if len(cfg.Addrs) > 0 {
		copyCfg.Addrs = append([]string(nil), cfg.Addrs...)
	}
	return &copyCfg
}

func redisHostForLog(cfg *database.RedisConfig) string {
	if cfg == nil {
		return ""
	}
	if cfg.Host != "" {
		return cfg.Host
	}
	if len(cfg.Addrs) > 0 {
		return cfg.Addrs[0]
	}
	return ""
}

func redisPortForLog(cfg *database.RedisConfig) int {
	if cfg == nil {
		return 0
	}
	return cfg.Port
}

func redisDatabaseForLog(cfg *database.RedisConfig) int {
	if cfg == nil {
		return 0
	}
	return cfg.Database
}

// runMigrations 执行数据库迁移
func (dm *DatabaseManager) runMigrations(ctx context.Context) error {
	if dm.config != nil {
		if err := dm.config.ValidateTransactionStartupPolicy(); err != nil {
			return err
		}
	}
	if dm.config.MigrationOptions == nil {
		return fmt.Errorf("migration options are required")
	}
	if errs := dm.config.MigrationOptions.Validate(); len(errs) != 0 {
		return fmt.Errorf("migration options rejected: %v", errs)
	}
	// Both stores are observed before either provider may create migration metadata.
	// Empty catalogs require an externally approved, identity-bound private artifact.
	pairedSQL, err := dm.GetMySQLDB()
	if err != nil {
		return fmt.Errorf("paired mysql migration connection unavailable: %w", err)
	}
	pairedDB, err := pairedSQL.DB()
	if err != nil {
		return fmt.Errorf("paired mysql migration pool unavailable: %w", err)
	}
	pairedMongo, err := dm.GetMongoClient()
	if err != nil {
		return fmt.Errorf("paired mongo migration connection unavailable: %w", err)
	}
	if dm.config.MySQLOptions == nil || dm.config.MongoDBOptions == nil {
		return fmt.Errorf("paired selected database options required")
	}
	selectedSQL, selectedMongo := dm.config.MySQLOptions.Database, dm.config.MongoDBOptions.Database
	if businessMongo := viper.GetString("mongodb.database"); businessMongo == "" || businessMongo != selectedMongo {
		return fmt.Errorf("migration selected mongodb does not match configured business database")
	}
	if override := dm.config.MigrationOptions.Database; override != "" && (override != selectedSQL || override != selectedMongo) {
		return fmt.Errorf("migration override does not match both configured selected databases")
	}
	pair, err := migration.PreflightCompatibilityPair(ctx, pairedDB, pairedMongo, migration.PairConfig{
		MySQLDatabase: selectedSQL, MongoDatabase: selectedMongo,
		BootstrapAuthorizationFile:   dm.config.MigrationOptions.BootstrapAuthorizationFile,
		BootstrapAuthorizationSHA256: dm.config.MigrationOptions.BootstrapAuthorizationSHA256,
		ExpectedSourceSHA:            version.Get().GitCommit,
	})
	if err != nil {
		return fmt.Errorf("paired migration preflight rejected: %w", err)
	}

	if !dm.config.MigrationOptions.Enabled {
		if err := pair.VerifyComplete(ctx); err != nil {
			return fmt.Errorf("disabled DDL schema verification rejected: %w", err)
		}
		logger.L(ctx).Infow("Database DDL is disabled; current schema pair verified", "component", "Migration", "result", "verified")
		return nil
	}

	// MySQL 迁移
	{
		database := selectedSQL
		migrationConfig := pair.MySQLConfig(dm.config.MigrationOptions.AutoSeed)

		migrator := migration.NewMigrator(pairedDB, migrationConfig)

		logger.L(ctx).Infow("Starting MySQL database migration...",
			"component", "MySQLMigration",
			"action", "migrate",
			"database", database,
		)
		version, migrated, merr := migrator.Run()
		if merr != nil {
			return fmt.Errorf("mysql migration failed: %w", merr)
		}

		if migrated {
			logger.L(ctx).Infow("✅ MySQL migration completed successfully",
				"component", "MySQLMigration",
				"action", "migrate",
				"result", "success",
				"version", version,
			)
		} else {
			logger.L(ctx).Infow("✅ MySQL schema is already up to date",
				"component", "MySQLMigration",
				"result", "up_to_date",
				"version", version,
			)
		}
	}

	// MongoDB follows this release's proved SQL target on the same borrowed client.
	{
		mongoDatabase := selectedMongo
		mongoClient := pairedMongo
		mongoConfig := pair.MongoConfig(dm.config.MigrationOptions.AutoSeed)

		mongoMigrator := migration.NewMongoMigrator(mongoClient, mongoConfig)
		logger.L(ctx).Infow("Starting MongoDB migration...",
			"component", "MongoDBMigration",
			"action", "migrate",
			"database", mongoDatabase,
		)
		mongoVersion, mongoMigrated, merr := mongoMigrator.Run()
		if merr != nil {
			return fmt.Errorf("mongodb migration failed: %w", merr)
		}

		if mongoMigrated {
			logger.L(ctx).Infow("✅ MongoDB migration completed successfully",
				"component", "MongoDBMigration",
				"action", "migrate",
				"result", "success",
				"version", mongoVersion,
			)
		} else {
			logger.L(ctx).Infow("✅ MongoDB schema is already up to date",
				"component", "MongoDBMigration",
				"result", "up_to_date",
				"version", mongoVersion,
			)
		}
		indexManager := mongo_indexes.NewIndexManager(mongoClient.Database(mongoDatabase))
		if err := indexManager.ReconcileUnifiedModelCatalogIndexes(ctx); err != nil {
			return fmt.Errorf("mongodb unified schema index reconcile failed: %w", err)
		}
		if err := indexManager.VerifyUnifiedModelCatalogIndexes(ctx); err != nil {
			return fmt.Errorf("mongodb unified schema index verification failed: %w", err)
		}
		if err := mongo_interpretation.VerifyReportCatalogIndexes(ctx, mongoClient.Database(mongoDatabase)); err != nil {
			return fmt.Errorf("mongodb report catalog index verification failed: %w", err)
		}
		logger.L(ctx).Infow("✅ MongoDB unified model-catalog and report catalog indexes verified",
			"component", "MongoDBMigration",
			"action", "verify_indexes",
			"result", "success",
		)
	}

	if err := pair.VerifyComplete(ctx); err != nil {
		return fmt.Errorf("final schema pair verification rejected: %w", err)
	}

	return nil
}
