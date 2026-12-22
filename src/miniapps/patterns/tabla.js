// Un inventario que se edita en la tabla, con totales, búsqueda y aviso de lo que se acaba.
function Botiquin() {
  const cosas = useList('cosas', { order: 'nombre' });
  const [q, setQ] = useState('');
  const vistas = q ? cosas.filter(c => matches(c.nombre, q)) : cosas;
  const caducan = cosas.filter(c => c.caduca && daysBetween(now(), c.caduca) <= 30);

  return html`
    <App title="Botiquín" wide summary=${caducan.length ? plural(caducan.length, 'cosa caduca pronto', 'cosas caducan pronto') : plural(cosas.length, 'cosa', 'cosas')}
      actions=${html`<Button icon="download" disabled=${!cosas.length} onClick=${() => saveFile('botiquin.csv', toCsv(cosas, ['nombre', 'cantidad', 'precio', 'caduca']), 'text/csv')}>CSV</Button>`}>
      <Form inline fields=${[
        { name: 'nombre', label: 'Qué', required: true },
        { name: 'cantidad', label: 'Cantidad', type: 'number', default: 1, min: 0 },
        { name: 'precio', label: 'Precio', type: 'money' },
        { name: 'caduca', label: 'Caduca', type: 'date' }]} onSave=${v => cosas.add(v)} />
      ${caducan.length > 0 && html`<Notice>${caducan.map(c => `${c.nombre}, ${day(c.caduca, 'short')}`).join('; ')}</Notice>`}
      ${cosas.length > 8 && html`<Search value=${q} onChange=${setQ} />`}
      <Table of=${vistas} empty="El botiquín está vacío" columns=${[
        { key: 'nombre', label: 'Qué' },
        { key: 'cantidad', label: 'Cantidad', type: 'number' },
        { key: 'precio', label: 'Precio', type: 'money' },
        { key: 'valor', label: 'Valor', type: 'money', get: c => (c.cantidad || 0) * (c.precio || 0), total: true },
        { key: 'caduca', label: 'Caduca', type: 'date' }]} />
    </App>`;
}
run(Botiquin);
