prelude
import Init.Notation
import Init.Tactics

/- Project a system history onto a single (device, command ID). Only a successful
   durable insert issues a permit. Losing a permit never recreates a fresh key.
   The second index counts actual starts, including starts whose reply was lost. -/
namespace CommandLedger

inductive Phase where
  | fresh
  | permitted
  | running
  | unknown
  | finished


inductive History : Phase → Nat → Prop where
  | empty : History .fresh 0
  | claim {n} : History .fresh n → History .permitted n
  | launch {n} : History .permitted n → History .running (Nat.succ n)
  | abandon {n} : History .permitted n → History .unknown n
  | interrupt {n} : History .running n → History .unknown n
  | cancel {n} : History .permitted n → History .finished n
  | finish {n} : History .running n → History .finished n
  -- Duplicate requests, conflicts, lost replies and reads issue no permit.
  | observe {p n} : History p n → History p n

def Safe (p : Phase) (n : Nat) : Prop :=
  match p with
  | .fresh | .permitted => n = 0
  | .running => n = 1
  | .unknown | .finished => n = 0 ∨ n = 1

theorem invariant {p n} (h : History p n) : Safe p n := by
  induction h with
  | empty => exact Eq.refl 0
  | claim _ ih => exact ih
  | launch _ ih => exact congrArg Nat.succ ih
  | abandon _ ih => exact Or.inl ih
  | interrupt _ ih => exact Or.inr ih
  | cancel _ ih => exact Or.inl ih
  | finish _ ih => exact Or.inr ih
  | observe _ ih => exact ih

theorem atMostOneStart {p n} (h : History p n) : n = 0 ∨ n = 1 := by
  have hs := invariant h
  cases p with
  | fresh => exact Or.inl hs
  | permitted => exact Or.inl hs
  | running => exact Or.inr hs
  | unknown => exact hs
  | finished => exact hs

-- A reservation without a result is compatible with both histories.
theorem ambiguousCrash : History .unknown 0 ∧ History .unknown 1 :=
  And.intro (.abandon (.claim .empty)) (.interrupt (.launch (.claim .empty)))

theorem cannotInferStarts (guess : Phase → Nat)
    (correct : ∀ (n : Nat), History .unknown n → guess .unknown = n) : False :=
  Nat.noConfusion (Eq.trans (Eq.symm (correct 0 ambiguousCrash.left))
    (correct 1 ambiguousCrash.right))

#check atMostOneStart
#check cannotInferStarts

end CommandLedger
