; UID41 acceptance fixture — arrays and scoped declarations through nested
; push/pop. Exercises the SMT2 function/array model printer at each level,
; including an unconstrained array declared inside the deepest scope (it must
; still receive a complete default model entry) and a scoped update to a
; global array that must disappear after pop.
;
; Active symbol sets per get-model:
;   A1 depth0 {gv, ga}
;   A2 depth1 {gv, ga, lv, la}
;   A3 depth2 {gv, ga, lv, la, dv, da}   (da unconstrained -> zero default)
;   A4 after pop deepest -> depth1 {gv, ga, lv, la}
;   A5 after pop outer   -> depth0 {gv, ga}
;   A6 after re-assert   -> depth0 {gv, ga, ev}
(set-logic QF_AUFBV)
(set-option :produce-models true)
(set-option :incremental true)

(declare-fun gv () (_ BitVec 8))
(declare-fun ga () (Array (_ BitVec 8) (_ BitVec 8)))
(assert (= gv #x01))
(assert (= (select ga #x00) #x10))
(check-sat)
(get-model)

(push 1)
  (declare-fun lv () (_ BitVec 8))
  (declare-fun la () (Array (_ BitVec 8) (_ BitVec 8)))
  (assert (= lv #x20))
  (assert (= (select la #x01) #x21))
  (assert (= (select ga #x01) #x11))
  (check-sat)
  (get-model)

  (push 1)
    (declare-fun dv () (_ BitVec 8))
    (declare-fun da () (Array (_ BitVec 8) (_ BitVec 8)))
    (assert (= dv #x30))
    ; da is deliberately unconstrained: it must still be printed.
    (check-sat)
    (get-model)
  (pop 1)

  (check-sat)
  (get-model)
(pop 1)

(check-sat)
(get-model)

(declare-fun ev () (_ BitVec 8))
(assert (= ev #x40))
(assert (= (select ga #x02) #x12))
(check-sat)
(get-model)

(exit)
