; UID41 acceptance fixture — nested push/pop level lifecycle.
; Checkpoint table (all rounds SAT; each model block must cover exactly the
; symbols active at that checkpoint and carry the level-specific values):
;   C1 depth1 {a=01, b=10}
;   C2 depth2 {a=01, b=10, c=20}
;   C3 depth3 {a=01, b=10, c=20, d=30}
;   C4 after pop deepest -> depth2 {a=01, b=10, c=20}   (d gone)
;   C5 after pop inner   -> depth1 {a=01, b=10}          (c gone)
;   C6 after pop outer + re-assert -> depth0 {a=01, e=40} (b gone, e new)
(set-logic QF_BV)
(set-option :produce-models true)
(set-option :incremental true)

(declare-fun a () (_ BitVec 8))
(assert (= a #x01))

(push 1)
  (declare-fun b () (_ BitVec 8))
  (assert (= b #x10))
  (check-sat)
  (get-model)

  (push 1)
    (declare-fun c () (_ BitVec 8))
    (assert (= c #x20))
    (check-sat)
    (get-model)

    (push 1)
      (declare-fun d () (_ BitVec 8))
      (assert (= d #x30))
      (check-sat)
      (get-model)
    (pop 1)

    (check-sat)
    (get-model)
  (pop 1)

  (check-sat)
  (get-model)
(pop 1)

(declare-fun e () (_ BitVec 8))
(assert (= e #x40))
(assert (= a #x01))
(check-sat)
(get-model)

(exit)
