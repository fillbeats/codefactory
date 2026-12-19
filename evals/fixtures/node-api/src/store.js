/**
 * In-memory todo storage. Every method returns copies, so callers cannot change stored todos by accident.
 */
export class TodoStore {
  #items = new Map();
  #nextId = 1;
  #now;

  /** @param {() => Date} [now] clock, replaceable in tests */
  constructor(now = () => new Date()) {
    this.#now = now;
  }

  /**
   * @param {{ done?: boolean, limit?: number, offset?: number }} [options]
   * @returns {{ total: number, items: object[] }}
   */
  list({ done, limit = 50, offset = 0 } = {}) {
    let items = [...this.#items.values()];
    if (done !== undefined) items = items.filter((todo) => todo.done === done);
    return { total: items.length, items: items.slice(offset, offset + limit).map((todo) => ({ ...todo })) };
  }

  get(id) {
    const todo = this.#items.get(id);
    return todo ? { ...todo } : null;
  }

  create({ title, done = false }) {
    const now = this.#now().toISOString();
    const todo = { id: this.#nextId++, title, done, createdAt: now, updatedAt: now };
    this.#items.set(todo.id, todo);
    return { ...todo };
  }

  update(id, changes) {
    const todo = this.#items.get(id);
    if (!todo) return null;
    Object.assign(todo, changes, { updatedAt: this.#now().toISOString() });
    return { ...todo };
  }

  remove(id) {
    return this.#items.delete(id);
  }
}
