; State-lifecycle fixture: a SAT round, then a FAILED (unsat) check inside a
; pushed scope, then pop and a fresh SAT round on the base formula. The last
; model block must be complete for every base symbol and must reflect only the
; post-pop constraints (no inheritance from the failed scoped check or the
; previous model).
(set-logic QF_AUFBV)
(set-option :produce-models true)
(set-option :incremental true)
(declare-fun lx () (_ BitVec 8))
(declare-fun ly () (_ BitVec 16))
(declare-fun la () (Array (_ BitVec 8) (_ BitVec 32)))
(declare-fun lm () (Array (_ BitVec 16) (_ BitVec 8)))
(assert (= lx #x01))
(assert (= ly (bvadd #x0000 (concat #x00 lx))))
(assert (= (select lm ly) #x42))
(assert (= (select la (select lm #x0001)) #x00000001))
(check-sat)
(get-model)
(push 1)
(assert (= lx #x02))
(assert (= (select la #x01) #x00000002))
(check-sat)
(pop 1)
(assert (= (select la #x03) #x00000003))
(assert (= (select lm #x0002) #x43))
(check-sat)
(get-model)
(exit)
