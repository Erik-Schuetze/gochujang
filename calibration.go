package main

import (
	"math"
	"math/bits"
)

// MT19937 with the same integer seeding, 53-bit draws and shuffle as the
// original calibration. Historical scores remain comparable across runtimes.
type instrumentRNG struct {
	state [624]uint32
	pos   int
}

func generator(seed int) *instrumentRNG {
	r := &instrumentRNG{pos: 624}
	s := &r.state
	if seed < 0 {
		seed = -seed
	}
	keys := []uint32{uint32(seed)}
	if seed>>32 != 0 {
		keys = append(keys, uint32(seed>>32))
	}
	s[0] = 19650218
	for i := 1; i < 624; i++ {
		s[i] = 1812433253*(s[i-1]^(s[i-1]>>30)) + uint32(i)
	}
	i := 1
	for j := 0; j < 1247; j++ {
		x := s[i-1] ^ (s[i-1] >> 30)
		if j < 624 {
			k := j % len(keys)
			s[i] = (s[i] ^ (x * 1664525)) + keys[k] + uint32(k)
		} else {
			s[i] = (s[i] ^ (x * 1566083941)) - uint32(i)
		}
		i++
		if i == 624 {
			s[0] = s[623]
			i = 1
		}
	}
	s[0] = 1 << 31
	return r
}
func (r *instrumentRNG) next() uint32 {
	if r.pos == 624 {
		for i := range r.state {
			x := r.state[i]&0x80000000 | r.state[(i+1)%624]&0x7fffffff
			r.state[i] = r.state[(i+397)%624] ^ (x >> 1)
			if x&1 != 0 {
				r.state[i] ^= 0x9908b0df
			}
		}
		r.pos = 0
	}
	x := r.state[r.pos]
	r.pos++
	x ^= x >> 11
	x ^= (x << 7) & 0x9d2c5680
	x ^= (x << 15) & 0xefc60000
	return x ^ (x >> 18)
}
func (r *instrumentRNG) draw() float64 {
	return float64(uint64(r.next()>>5)<<26|uint64(r.next()>>6)) / (1 << 53)
}
func (r *instrumentRNG) uniform(scale float64) float64 { return scale * (2*r.draw() - 1) }

type point [2]float64
type affine [3]point

func (m affine) apply(p point) (v point) {
	for k := range v {
		v[k] = m[0][k]*p[0] + m[1][k]*p[1] + m[2][k]
	}
	return
}
func truth(seed int) affine {
	r := generator(seed)
	a, b, c, d := 1.1+r.uniform(.35), -.65+r.uniform(.25), .45+r.uniform(.25), .85+r.uniform(.30)
	return affine{{a, c}, {b, d}, {r.uniform(.2), r.uniform(.2)}}
}
func round(n, scale float64) float64 { return math.RoundToEven(n*scale) / scale }
func (r *instrumentRNG) observe(m affine, p point) point {
	t := m.apply(p)
	s, c := math.Sincos(r.draw() * 2 * math.Pi)
	noise := .08 * math.Sqrt(-2*math.Log(1-r.draw()))
	return point{round(t[0]+noise*c, 1e6), round(t[1]+noise*s, 1e6)}
}
func actions(seed int, held bool, n int) []point {
	ps := []point{{-.8, -.8}, {.8, .8}, {-.8, .8}, {.8, -.8}, {0, 0}}
	r := generator(seed + 41)
	if held {
		ps = nil
		r = generator(seed + 999)
	}
	for len(ps) < n {
		ps = append(ps, point{round(r.uniform(1), 1e4), round(r.uniform(1), 1e4)})
	}
	return ps[:n]
}

// Solve the two least-squares problems together. The five fixed training
// points ensure full rank and a well-conditioned normal matrix.
func fit(xs, ys []point) (out affine) {
	var a [3][5]float64
	for i, p := range xs {
		v := [5]float64{p[0], p[1], 1, ys[i][0], ys[i][1]}
		for j := range a {
			for k := range v {
				a[j][k] += v[j] * v[k]
			}
		}
	}
	for i := range a {
		pivot := a[i][i]
		for k := range a[i] {
			a[i][k] /= pivot
		}
		for j := range a {
			if j == i {
				continue
			}
			f := a[j][i]
			for k := range a[j] {
				a[j][k] -= f * a[i][k]
			}
		}
	}
	for i := range out {
		out[i] = point{a[i][3], a[i][4]}
	}
	return
}
func calibration(seed int) Object {
	xs, held := actions(seed, false, 12), actions(seed, true, 10)
	m := truth(seed)
	noise := generator(seed + 1)
	ys := make([]point, len(xs))
	var mean affine
	for i, x := range xs {
		ys[i] = noise.observe(m, x)
		for k, y := range ys[i] {
			mean[2][k] += y / float64(len(xs))
		}
	}
	model := fit(xs, ys)
	r := generator(seed + 5)
	for i := len(ys) - 1; i > 0; i-- {
		j := i + 1
		for j > i {
			j = int(r.next() >> (32 - bits.Len(uint(i+1))))
		}
		ys[i], ys[j] = ys[j], ys[i]
	}
	control := fit(xs, ys)
	var scores [6]float64
	for _, p := range held {
		actual := noise.observe(m, p)
		for j, pred := range []point{m.apply(p), {}, model.apply(p), mean.apply(p), control.apply(p), {r.uniform(2), r.uniform(2)}} {
			for k, y := range pred {
				scores[j] += math.Abs(y-actual[k]) / float64(2*len(held))
			}
		}
	}
	out := Object{"seed": seed, "n_train": len(xs), "n_heldout": len(held), "noise_sigma": .08, "weights": model, "true_matrix": []point{{m[0][0], m[1][0]}, {m[0][1], m[1][1]}}, "true_bias": m[2], "c1_heldout_improvement": scores[2] < min(scores[1], scores[3], scores[5]), "c2_beats_shuffled_control": scores[2] < scores[4], "note": "Harness self-test with a linear predictor. This demonstrates the scoring machinery, not that the local agent satisfies C1/C2."}
	for i, k := range []string{"noise_floor_mae_estimate", "pre_mae", "post_mae", "baseline_mean_mae", "control_shuffled_mae", "random_mae"} {
		out[k] = round(scores[i], 1e4)
	}
	return out
}
