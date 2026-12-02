/*
 * Studious Koda in the corner. Decorative only: pointer-events none so she
 * never blocks a tap, hidden from screen readers, and she stays out of the
 * editor (App only renders her on Library / Calendar).
 */
export function Mascot() {
  return (
    <img
      className="mascot-corner"
      src="/brand/koda-studious.png"
      alt=""
      aria-hidden="true"
      draggable={false}
    />
  );
}
