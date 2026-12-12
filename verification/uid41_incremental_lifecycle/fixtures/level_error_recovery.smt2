; UID41 acceptance fixture — illegal level recovery.
; Lifecycle: outer push (depth 1) -> inner push (depth 2) -> pop inner
; -> illegal (pop 2 while only depth 1 is open; must be reported but must
; NOT terminate the session) -> corrected pop outer -> re-assert and final
; checkpoint. Every check-sat must be emitted in order with the model block
; matching the active level.
;
; Checkpoint table:
;   E1 depth2 {r0=01, r1=11, r2=22}
;   E2 after pop inner -> depth1 {r0=01, r1=11}
;   E3 after rejected illegal pop (pop 2) -> still depth1 {r0=01, r1=11}
;   E4 after corrected pop outer + re-assert -> depth0 {r0=01, r3=33}
(set-logic QF_BV)
(set-option :produce-models true)
(set-option :incremental true)

(declare-fun r0 () (_ BitVec 8))
(assert (= r0 #x01))

(push 1)
  (declare-fun r1 () (_ BitVec 8))
  (assert (= r1 #x11))

  (push 1)
    (declare-fun r2 () (_ BitVec 8))
    (assert (= r2 #x22))
    (check-sat)
    (get-model)
  (pop 1)

  (check-sat)
  (get-model)

  ; Illegal level: two scopes requested but only one (outer) is open.
  ; The solver/parser must report this command and continue.
  (pop 2)

  ; The rejected pop changed nothing: depth is still 1.
  (check-sat)
  (get-model)
(pop 1)

(declare-fun r3 () (_ BitVec 8))
(assert (= r3 #x33))
(assert (= r0 #x01))
(check-sat)
(get-model)

(exit)
