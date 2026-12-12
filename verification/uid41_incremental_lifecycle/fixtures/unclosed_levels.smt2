; UID41 acceptance fixture — unclosed levels at session end.
; Two push scopes are opened and never popped; the session must still emit
; the complete checkpoint sequence and report the two unclosed levels on
; stderr when the input ends.
;
; Checkpoint table (all SAT):
;   U1 depth0 {u0=01}
;   U2 depth1 {u0=01, u1=11}
;   U3 depth2 {u0=01, u1=11, u2=22}
(set-logic QF_BV)
(set-option :produce-models true)
(set-option :incremental true)

(declare-fun u0 () (_ BitVec 8))
(assert (= u0 #x01))
(check-sat)
(get-model)

(push 1)
  (declare-fun u1 () (_ BitVec 8))
  (assert (= u1 #x11))
  (check-sat)
  (get-model)

(push 1)
  (declare-fun u2 () (_ BitVec 8))
  (assert (= u2 #x22))
  (check-sat)
  (get-model)

(exit)
