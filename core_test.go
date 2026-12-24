package main

import (
	"testing"
)

func TestCalibration(t *testing.T) {
	c := calibration(20261203)
	for k, v := range (Object{"pre_mae": .6431, "post_mae": .0842, "noise_floor_mae_estimate": .0747, "control_shuffled_mae": .5003, "random_mae": 1.2524, "baseline_mean_mae": .6386, "c1_heldout_improvement": true, "c2_beats_shuffled_control": true}) {
		if c[k] != v {
			t.Errorf("%s got %v want %v", k, c[k], v)
		}
	}
}
func fixture(t *testing.T) *app {
	t.Helper()
	a := load(t.TempDir())
	a.setup()
	t.Cleanup(a.close)
	return a
}
func TestMigrationAndSearch(t *testing.T) {
	a := fixture(t)
	a.migrate()
	if integer(a.scalar("PRAGMA user_version")) != 2 {
		t.Fatal("wrong schema")
	}
	key := a.indexed("notes", "N", "", Object{"text": "ochre shell"})
	if r := a.search("ochre", "notes", "", 3); len(r) != 1 || r[0]["id"] != key {
		t.Fatal(r)
	}
}
func TestDemo(t *testing.T) {
	a := fixture(t)
	r := a.runOne(t.Context(), options{mode: "open", mock: true})
	if r["state"] != "finished" {
		t.Fatal(r)
	}
	if integer(a.scalar("SELECT count(*) FROM predictions WHERE resolved=1")) != 1 {
		t.Fatal("unresolved prediction")
	}
	if integer(a.scalar("SELECT count(*) FROM artifacts")) < 2 {
		t.Fatal("missing artifacts")
	}
}
func TestSnapshot(t *testing.T) {
	a := fixture(t)
	a.runOne(t.Context(), options{mode: "open", mock: true})
	result := a.publish(t.Context(), publisher{dry: true})
	if integer(obj(result["counts"])["artifacts"]) != 0 || integer(a.scalar("SELECT count(*) FROM artifacts")) != 2 {
		t.Fatal("withholding modified live data")
	}
}
