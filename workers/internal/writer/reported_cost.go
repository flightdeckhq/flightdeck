package writer

import (
	"math"
	"math/big"
	"strconv"
)

// costReportedPlaces is how many decimal places of a reported cost are
// kept: the scale of events.cost_reported on Postgres, NUMERIC(14, 8).
// SQLite's column has no scale and would keep every digit, so without
// rounding here the API would return a different cost for the same event
// on each database.
const costReportedPlaces = 8

// costReportedLimit is the first amount events.cost_reported cannot
// hold on Postgres: NUMERIC(14, 8) has six digits before the point.
// Ingestion refuses such a cost (maxCostReported in its token_cost.go).
const costReportedLimit = 1_000_000

// storedCost is a reported cost as both databases store it: rounded to
// costReportedPlaces, a half away from zero. nil when there is none, or
// when it is not an amount the Postgres column holds after rounding.
//
// It rounds the shortest decimal text that reads back as the number,
// which is what the client wrote and what pgx sends to Postgres, so the
// result is the one Postgres' own rounding gives. The binary value
// itself lies a little above or below a decimal half, and scaling it by
// 1e8 adds an error of its own; both can round the other way.
func storedCost(cost *float64) *float64 {
	// NaN fails the comparison too.
	if cost == nil || !(math.Abs(*cost) < costReportedLimit) {
		return nil
	}
	decimal, ok := new(big.Rat).SetString(strconv.FormatFloat(*cost, 'f', -1, 64))
	if !ok {
		return nil
	}
	rounded, err := strconv.ParseFloat(decimal.FloatString(costReportedPlaces), 64)
	if err != nil || math.Abs(rounded) >= costReportedLimit {
		return nil
	}
	return &rounded
}
