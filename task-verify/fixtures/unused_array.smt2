; Completeness fixture: 'unused_array' is declared but never mentioned in any
; assertion. get-model must still report it (with a valid default value);
; the reader must not be forced to invent the assignment.
(set-logic QF_AUFBV)
(set-option :produce-models true)
(declare-fun v () (_ BitVec 8))
(declare-fun used_array () (Array (_ BitVec 4) (_ BitVec 16)))
(declare-fun unused_array () (Array (_ BitVec 8) (_ BitVec 32)))
(assert (= v #x7f))
(assert (= (select used_array #x9) #x1234))
(check-sat)
(get-model)
(exit)
