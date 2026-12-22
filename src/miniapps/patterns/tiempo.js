// Un temporizador que apunta lo hecho al acabar: sigue corriendo con la app cerrada y avisa.
function Estudio() {
  const [minutos, setMinutos] = useValue('minutos', 25);
  const [tema, setTema] = useValue('tema', '');
  const sesiones = useList('sesiones', { order: 'newest' });
  const reloj = useTimer('sesion', { minutes: minutos, text: 'Fin de la sesión', onEnd: () => sesiones.add({ minutos, tema: tema || 'Sin tema' }) });
  const hoy = sum(sesiones.filter(s => sameDay(s.at)), 'minutos');
  const semana = lastDays(7).map(d => ({ label: day(d, 'week').slice(0, 1).toUpperCase(), value: sum(sesiones.filter(s => sameDay(s.at, d)), 'minutos'), on: d === today() }));
  const temas = countBy(sesiones, 'tema');

  return html`
    <App title="Estudio" summary=${hoy ? `${dur(hoy * 60)} hoy` : 'Hoy aún nada'}>
      <Split side=${html`
        <Section title="Esta semana" detail=${dur(sum(semana, 'value') * 60)}><Chart data=${semana} height=${130} unit="min" /></Section>
        ${sesiones.length > 0 && html`<Section title="Por tema"><Chart kind="parts" data=${temas} /></Section>`}`}>
        <Clock of=${reloj} />
        <Field label="Tema" value=${tema} onChange=${setTema} placeholder="Qué vas a estudiar" />
        <Choice label="Duración" options=${[15, 25, 50].map(m => ({ value: m, label: m + ' min' }))} value=${minutos} onChange=${setMinutos} />
        <Section title="Sesiones" count=${sesiones.length}>
          <List of=${sesiones} empty="Al acabar una sesión se apunta sola" item=${s => html`
            <Item title=${s.tema} detail=${when(s.at)} after=${dur(s.minutos * 60)} onRemove=${() => sesiones.remove(s)} />`} />
        </Section>
      </Split>
    </App>`;
}
run(Estudio);
