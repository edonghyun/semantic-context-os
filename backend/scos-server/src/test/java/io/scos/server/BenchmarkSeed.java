package io.scos.server;

import java.util.Set;
import org.springframework.jdbc.datasource.DriverManagerDataSource;

/** Loads deterministic synthetic data into the runner's freshly migrated, private database. */
public final class BenchmarkSeed {
  private BenchmarkSeed() {}

  public static void main(String[] args) {
    var dataSource =
        new DriverManagerDataSource(
            System.getenv("SCOS_DB_URL"),
            System.getenv("SCOS_DB_USER"),
            System.getenv("SCOS_DB_PASSWORD"));
    var fixture = new DaemonAccessSeed(dataSource);
    fixture.seed();
    int hidden = Integer.parseInt(args[0]);
    for (int i = 0; i < hidden; i++) fixture.document("hidden-" + i, Set.of());
  }
}
