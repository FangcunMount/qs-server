package runtimeclosure

import (
	"database/sql"
	"os"
	"testing"

	domain "github.com/FangcunMount/qs-server/internal/apiserver/domain/modelcatalog"
	catalog "github.com/FangcunMount/qs-server/internal/apiserver/infra/mongo/modelcatalog"
	port "github.com/FangcunMount/qs-server/internal/apiserver/port/modelcatalog"
	migrationpkg "github.com/FangcunMount/qs-server/internal/pkg/migration"
	_ "github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/require"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

func TestM1OwnedDeveloperBootstrap(t *testing.T) {
	const sqlName = "qs_runtime_closure_20261110"
	const mongoName = "qs_m1_test"
	sqlDB, err := sql.Open("mysql", os.Getenv("M1_TEST_SQL_DSN"))
	require.NoError(t, err)
	defer sqlDB.Close()
	client, err := mongo.Connect(t.Context(), options.Client().ApplyURI(os.Getenv("M1_TEST_MONGO_URI")))
	require.NoError(t, err)
	defer client.Disconnect(t.Context())

	pair := runtimeClosurePristinePair(t, sqlDB, sqlName, client, mongoName)
	_, _, err = migrationpkg.NewMigrator(sqlDB, pair.MySQLConfig(false)).Run()
	require.NoError(t, err)
	_, _, err = migrationpkg.NewMongoMigrator(client, pair.MongoConfig(false)).Run()
	require.NoError(t, err)
	_, err = sqlDB.ExecContext(t.Context(), "INSERT INTO rm_tx_binding VALUES(?,?,?,1)", "qs.mysql", "qs-dev-mysql", "dev-1")
	require.NoError(t, err)
	_, err = client.Database(mongoName).Collection("rm_tx_binding").InsertOne(t.Context(), bson.M{"_id": "qs.mongo", "store_id": "qs-dev-mongo", "writer_epoch": "dev-1", "schema_version": 1})
	require.NoError(t, err)
	sqlVersion, mongoVersion, _, err := migrationpkg.EmbeddedMigrationResources()
	require.NoError(t, err)
	require.EqualValues(t, 111, sqlVersion)
	require.EqualValues(t, 44, mongoVersion)
	repo := catalog.NewRepository(client.Database(mongoName))
	require.NoError(t, repo.UpsertPublishedModel(t.Context(), &port.PublishedModel{
		Kind: domain.KindScale, Code: "M1-OWNED-CATALOG", Version: "1", Title: "M1 isolated catalog fixture",
		ReleaseStatus: domain.ReleaseStatusActive, DefinitionV2: &domain.Definition{},
		QuestionnaireCode: "M1-OWNED-QUESTIONNAIRE", QuestionnaireVersion: "1",
	}))
	t.Log("M1 owned schema pair, both fixture bindings and the synthetic catalog record installed")
}
