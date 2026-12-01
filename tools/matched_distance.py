"""Measurement questions at matched size, against two disjoint real references (PDH calib/eval).

Wasserstein distances on count distributions grow with sample size, so a 10k-triple run (~300
measurements) can't be compared directly with a reference of 1500. Here the real references are
subsampled site by site down to the run's number of measurements, many times, giving:
  - the noise floor: distance between two real samples (calib vs eval) of that size;
  - each run's distance to the eval reference at the same size (median [5%-95%]).

    python tools/matched_distance.py resources/reference/pdh_calib_reference.ttl \
        resources/reference/pdh_eval_reference.ttl run1/output.ttl [run2/output.ttl ...]
"""
import sys, os, random, collections, statistics as st
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from measurement_distribution import wasserstein
from rdflib import Graph, RDF, URIRef
O="https://w3id.org/OntoPFAS#"; S="http://www.w3.org/ns/sosa/"
def sites(path):
    g=Graph(); g.parse(path); by=collections.defaultdict(list)
    for o in g.subjects(RDF.type, URIRef(S+"Observation")):
        loc=next(g.objects(o,URIRef(O+"measuredIn")),None); p=next(g.objects(o,URIRef(O+"measuredPfas")),None)
        by[loc].append(p)
    return list(by.values())
def stats(sitelist):
    sub=collections.Counter(p for s in sitelist for p in s)
    return list(sub.values()), [len(s) for s in sitelist]
def sample(sl, n, rng):
    sl=sl[:]; rng.shuffle(sl); out=[]; t=0
    for s in sl:
        if t>=n: break
        out.append(s); t+=len(s)
    return out
cal, ev = sites(sys.argv[1]), sites(sys.argv[2])
rng=random.Random(0); K=200
def floor(n):
    a=[];b=[]
    for _ in range(K):
        x=stats(sample(cal,n,rng)); y=stats(sample(ev,n,rng))
        a.append(wasserstein(x[0],y[0])); b.append(wasserstein(x[1],y[1]))
    return a,b
runs=[(r, sites(r)) for r in sys.argv[3:]]
n=round(st.mean([len(p) for _, sl in runs for p in [sum(sl, [])]])) if runs else 300
a,b=floor(n)
q=lambda v:(f"{st.median(v):.2f} [{sorted(v)[int(.05*K)]:.2f}-{sorted(v)[int(.95*K)]:.2f}]")
print(f"real vs real (calib vs eval), {n} measurements each: per substance W {q(a)} | per location W {q(b)}")
x=stats(sample(ev,n,rng)); print(f"  real sample: {len(x[0])} substances, max {max(x[0])}, per location mean {st.mean(x[1]):.1f}")
for r, s in runs:
    m,l=stats(s); A=[];B=[]
    for _ in range(K):
        y=stats(sample(ev,sum(m),rng)); A.append(wasserstein(m,y[0])); B.append(wasserstein(l,y[1]))
    print(f"{r} ({sum(m)} meas.) vs eval: per substance W {q(A)} | per location W {q(B)}")
