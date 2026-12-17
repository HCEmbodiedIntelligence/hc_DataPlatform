import styles from "./ProportionalBar.module.css";

export interface ProportionalBarSegment {
  readonly key: string;
  readonly label: string;
  readonly value: number;
  readonly color: string;
  readonly displayValue?: string;
  readonly percentText?: string;
}

export function ProportionalBar({
  segments,
  height = 10,
  ariaLabel,
  showLegend = false,
}: {
  readonly segments: readonly ProportionalBarSegment[];
  readonly height?: number;
  readonly ariaLabel?: string;
  readonly showLegend?: boolean;
}) {
  const nonZero = segments.filter((segment) => segment.value > 0);
  const total = nonZero.reduce((sum, segment) => sum + segment.value, 0);

  return (
    <div className={styles.wrapper}>
      <div
        className={styles.track}
        style={{ height }}
        role={ariaLabel ? "img" : undefined}
        aria-label={ariaLabel}
      >
        {total > 0
          ? nonZero.map((segment) => {
              const pct = (segment.value / total) * 100;
              const label = `${segment.label}${segment.displayValue ? ` ${segment.displayValue}` : ""}${segment.percentText ? ` (${segment.percentText})` : ` (${pct.toFixed(1)}%)`}`;
              return (
                <span
                  key={segment.key}
                  className={styles.segment}
                  style={{
                    flexGrow: segment.value,
                    flexBasis: 0,
                    backgroundColor: segment.color,
                  }}
                  title={label}
                />
              );
            })
          : null}
      </div>
      {showLegend && segments.length > 0 ? (
        <ul className={styles.legend}>
          {segments.map((segment) => (
            <li key={segment.key} className={styles.legendItem}>
              <i
                className={styles.swatch}
                style={{ backgroundColor: segment.color }}
                aria-hidden="true"
              />
              <span>{segment.label}</span>
              {segment.displayValue ? (
                <span className={styles.legendValue}>{segment.displayValue}</span>
              ) : null}
              {segment.percentText ? (
                <span className={styles.legendPercent}>{segment.percentText}</span>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
