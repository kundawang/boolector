; UID41 acceptance fixture — illegal pop at root level followed by recovery.
; (pop 1) with zero open scopes is an illegal level; the command is reported
; and rejected, then a normal check/get-model round still completes.
(set-logic QF_BV)
(set-option :produce-models true)
(set-option :incremental true)

(declare-fun q () (_ BitVec 8))
(assert (= q #x7e))
(check-sat)
(get-model)

(pop 1)

(check-sat)
(get-model)

(exit)
