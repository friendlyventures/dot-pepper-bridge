import {DatabaseSync} from 'node:sqlite';

export function database(path = ':memory:') {
  const db = new DatabaseSync(path);
  return {
    close: () => db.close(),
    exec: sql => db.exec(sql),
    prepare(sql) {
      function statement(args) {
        const query = db.prepare(sql);
        return {
          bind: (...values) => statement(values),
          run: () => ({meta: query.run(...args), success: true}),
          all: () => ({results: query.all(...args), success: true}),
          first(column) {
            const row = query.get(...args);
            return (column ? row?.[column] : row) ?? null;
          }
        };
      }
      return statement([]);
    },
    batch(queries) {
      db.exec('BEGIN');
      try {
        const results = queries.map(q => q.run());
        db.exec('COMMIT');
        return results;
      } catch (error) {
        db.exec('ROLLBACK');
        throw error;
      }
    }
  };
}
