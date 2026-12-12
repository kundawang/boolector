; UID41 compatibility fixture — ordinary non-incremental single-round file
; (no push/pop, no :incremental). Output must remain exactly the historical
; Boolector SMT2 model format and match the pristine baseline binary.
(set-logic QF_AUFBV)
(set-option :produce-models true)

(declare-fun c0 () (_ BitVec 8))
(declare-fun c1 () (_ BitVec 16))
(declare-fun flag () Bool)
(declare-fun tab () (Array (_ BitVec 8) (_ BitVec 32)))
(declare-fun idx () (Array (_ BitVec 8) (_ BitVec 8)))

(assert (= c0 #x2a))
(assert (= c1 (bvadd #x0001 (concat #x00 c0))))
(assert flag)
(assert (= (select idx c0) #x07))
(assert (= (select tab (select idx c0)) #xdeadbeef))
(assert (= (select tab #x00) #x00000001))

(check-sat)
(get-model)
(exit)
