selfprivacy-api-packages:
{ config
, lib
, pkgs
, ...
}:

let
  cfg = config.services.selfprivacy-api;
  config-id = "default";
  nixos-rebuild = "${config.system.build.nixos-rebuild}/bin/nixos-rebuild";
  nix = "${config.nix.package.out}/bin/nix";
  selfprivacy-graphql-api = selfprivacy-api-packages.${pkgs.stdenv.hostPlatform.system}.default;
  pam-email-selfprivacy = selfprivacy-api-packages.${pkgs.stdenv.hostPlatform.system}.pam-email-selfprivacy;
  workerPython = pkgs.python312.withPackages (ps: [ selfprivacy-graphql-api ps.huey ]);
  sp-fetch-remote-module = pkgs.writeShellApplication {
    name = "sp-fetch-remote-module";
    runtimeInputs = [ config.nix.package.out ];
    text = ''
      if [ "$#" -ne 1 ]; then
        echo "Usage: $0 <URL>"
        exit 1
      fi

      URL="$1"
      nix eval --file /etc/sp-fetch-remote-module.nix --raw --apply "f: f { flakeURL = \"$URL\"; }"
    '';
  };

  rebuildState = pkgs.writeShellScript "sp-rebuild-state" ''
    set -eu
    dir=/run/sp-rebuild-state
    mkdir -p "$dir"
    phase=$2
    if [ "$phase" = result ]; then
      phase=''${SERVICE_RESULT:-unknown}
      if [ "$phase" = success ] && { [ "''${EXIT_CODE:-}" != exited ] || [ "''${EXIT_STATUS:-}" != 0 ]; }; then
        phase=interrupted
      fi
      mkdir -p "$dir/results"
      printf '%s\n' "$phase" > "$dir/results/$INVOCATION_ID.tmp"
      mv "$dir/results/$INVOCATION_ID.tmp" "$dir/results/$INVOCATION_ID"
    fi
    printf '%s %s\n' "$INVOCATION_ID" "$phase" > "$dir/$1.tmp"
    mv "$dir/$1.tmp" "$dir/$1"
  '';

  sp = config.selfprivacy;
  domain = sp.domain;
  unix-user = "selfprivacy-api";

  oauth-client-id = "selfprivacy-api";
  oauth-redirect-uri = "https://api.${domain}/login/callback";
in
{
  options.services.selfprivacy-api = {
    enable = lib.mkOption {
      default = true;
      type = lib.types.bool;
      description = ''
        Enable SelfPrivacy API service
      '';
    };
    traceMemory = lib.mkOption {
      default = false;
      type = lib.types.bool;
      description = ''
        Enable memory tracing of SelfPrivacy API main process
      '';
    };
    opentelemetry = {
      enable = lib.mkOption {
        default = false;
        type = lib.types.bool;
        description = ''
          Enable OpenTelemetry instrumentation for SelfPrivacy services
        '';
      };
      endpoint = lib.mkOption {
        type = lib.types.str;
        default = "http://localhost:4317";
        description = ''
          OTLP gRPC endpoint URL
        '';
      };
      serviceName = lib.mkOption {
        type = lib.types.str;
        default = "selfprivacy-api";
        description = ''
          Service name for telemetry traces
        '';
      };
      instanceId = lib.mkOption {
        type = lib.types.str;
        default = "unknown-instance";
        description = ''
          Service instance ID for telemetry traces
        '';
      };
      headers = lib.mkOption {
        type = lib.types.str;
        default = "";
        example = "key1=value1,key2=value2";
        description = ''
          Additional headers to send with OTLP requests
        '';
      };
    };
  };
  config = lib.mkIf cfg.enable {
    users = {
      users."selfprivacy-api" = {
        isNormalUser = false;
        isSystemUser = true;
        extraGroups = [ "opendkim" ];
        group = "selfprivacy-api";
      };
      groups = {
        "selfprivacy-api".members = [ unix-user ];
        keys.members = [ unix-user ];
        redis-sp-api.members = [ unix-user ];
      };
    };

    systemd = {
      tmpfiles.rules = [
        "d /run/selfprivacy-api 0700 root root -"
        "d /run/sp-rebuild-state/results 0755 root root 10d"
      ];
      services = {
        selfprivacy-api = {
          description = "API Server used to control system from the mobile application";
          environment =
            config.nix.envVars
            // {
              HOME = "/root";
              PYTHONUNBUFFERED = "1";
              SSL_CERT_FILE = config.security.pki.caBundle;
              SP_API_OTEL_ENABLED = toString cfg.opentelemetry.enable;
              KANIDM_ADMIN_TOKEN_FILE =
                sp.passthru.auth.mkServiceAccountTokenFP unix-user;
            }
            // config.networking.proxy.envVars
            // (lib.optionalAttrs cfg.traceMemory {
              PYTHONTRACEMALLOC = "1";
            })
            // (lib.optionalAttrs cfg.opentelemetry.enable
              {
                OTEL_EXPORTER_OTLP_ENDPOINT = cfg.opentelemetry.endpoint;
                OTEL_EXPORTER_OTLP_PROTOCOL = "grpc";
                OTEL_EXPORTER_OTLP_HEADERS = cfg.opentelemetry.headers;
                OTEL_SERVICE_NAME = cfg.opentelemetry.serviceName;
                OTEL_SERVICE_INSTANCE_ID = cfg.opentelemetry.instanceId;
                OTEL_TRACES_SAMPLER = "traceidratio";
                OTEL_TRACES_SAMPLER_ARG = "1.0";
                OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED = "true";
                OTEL_PYTHON_LOG_CORRELATION = "true";
              }
            );
          path = [
            "/var/"
            "/var/dkim/"
            pkgs.coreutils
            pkgs.gnutar
            pkgs.xz.bin
            pkgs.gzip
            pkgs.gitMinimal
            config.nix.package.out
            pkgs.restic
            pkgs.rclone
            pkgs.mkpasswd
            pkgs.util-linux
            pkgs.e2fsprogs
            pkgs.iproute2
            pkgs.nixfmt
            pkgs.postgresql_16.out
            sp-fetch-remote-module
            config.services.kanidm.package
          ];
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          wantedBy = [ "multi-user.target" ];
          serviceConfig = {
            # Do not forget to edit Postgres identMap if you change the user!
            User = "root";
            ExecStart = "${selfprivacy-graphql-api}/bin/app.py";
            Restart = "always";
            RestartSec = "5";
            Slice = "selfprivacy_api.slice";
          };
        };
        selfprivacy-api-worker = {
          description = "Task worker for SelfPrivacy API";
          environment =
            config.nix.envVars
            // {
              HOME = "/root";
              PYTHONUNBUFFERED = "1";
              SSL_CERT_FILE = config.security.pki.caBundle;
              SP_API_OTEL_ENABLED = toString cfg.opentelemetry.enable;
            }
            // config.networking.proxy.envVars
            // (lib.optionalAttrs cfg.opentelemetry.enable
              {
                OTEL_EXPORTER_OTLP_ENDPOINT = cfg.opentelemetry.endpoint;
                OTEL_EXPORTER_OTLP_PROTOCOL = "grpc";
                OTEL_EXPORTER_OTLP_HEADERS = cfg.opentelemetry.headers;
                OTEL_SERVICE_NAME = "${cfg.opentelemetry.serviceName}-worker";
                OTEL_SERVICE_INSTANCE_ID = cfg.opentelemetry.instanceId;
                OTEL_TRACES_SAMPLER = "traceidratio";
                OTEL_TRACES_SAMPLER_ARG = "1.0";
                OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED = "true";
                OTEL_PYTHON_LOG_CORRELATION = "true";
              }
            );
          path = [
            "/var/"
            "/var/dkim/"
            pkgs.coreutils
            pkgs.gnutar
            pkgs.xz.bin
            pkgs.gzip
            pkgs.gitMinimal
            config.nix.package.out
            pkgs.restic
            pkgs.rclone
            pkgs.mkpasswd
            pkgs.util-linux
            pkgs.e2fsprogs
            pkgs.iproute2
            pkgs.nixfmt
            pkgs.postgresql_16.out
            sp-fetch-remote-module
            config.services.kanidm.package
          ];
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          wantedBy = [ "multi-user.target" ];
          serviceConfig = {
            # Do not forget to edit Postgres identMap if you change the user!
            User = "root";
            ExecStart = "${workerPython}/bin/python -m huey.bin.huey_consumer selfprivacy_api.task_registry.huey";
            Restart = "always";
            RestartSec = "5";
            Slice = "selfprivacy_api.slice";
          };
        };
        sp-nixos-rebuild = {
          description = "nixos-rebuild switch";
          environment =
            config.nix.envVars
            // {
              HOME = "/root";
            }
            // config.networking.proxy.envVars;
          # TODO figure out how to get dependencies list reliably
          path = [
            pkgs.coreutils
            pkgs.gnutar
            pkgs.xz.bin
            pkgs.gzip
            pkgs.gitMinimal
            config.nix.package.out
          ];
          # TODO set proper timeout for reboot instead of service restart
          serviceConfig = {
            User = "root";
            WorkingDirectory = "/etc/nixos";
            ExecStartPre = "${rebuildState} %n rebuild";
            ExecStopPost = "${rebuildState} %n result";
            ExecStart = ''
              ${nixos-rebuild} switch --log-format internal-json --flake .#${config-id}
            '';
            KillMode = "mixed";
            SendSIGKILL = "no";
            StandardOutput = "journal";
            StandardError = "journal";
          };
          restartIfChanged = false;
          unitConfig.X-StopOnRemoval = false;
        };
        sp-nixos-upgrade = {
          # protection against simultaneous runs
          after = [ "sp-nixos-rebuild.service" ];
          description = "Upgrade NixOS and SP modules to latest versions";
          environment =
            config.nix.envVars
            // {
              HOME = "/root";
            }
            // config.networking.proxy.envVars;
          # TODO figure out how to get dependencies list reliably
          path = [
            pkgs.coreutils
            pkgs.gnutar
            pkgs.xz.bin
            pkgs.gzip
            pkgs.gitMinimal
            config.nix.package.out
          ];
          serviceConfig = {
            User = "root";
            WorkingDirectory = "/etc/nixos";
            # TODO get URL from systemd template parameter?
            ExecStartPre = [
              "${rebuildState} %n prepare"
              "${nix} flake update"
              "${rebuildState} %n rebuild"
            ];
            ExecStopPost = "${rebuildState} %n result";
            ExecStart = ''
              ${nixos-rebuild} switch --log-format internal-json --flake .#${config-id}
            '';
            KillMode = "mixed";
            SendSIGKILL = "no";
            StandardOutput = "journal";
            StandardError = "journal";
          };
          restartIfChanged = false;
          unitConfig.X-StopOnRemoval = false;
        };
        sp-nixos-rollback = {
          # protection against simultaneous runs
          after = [
            "sp-nixos-rebuild.service"
            "sp-nixos-upgrade.service"
          ];
          description = "Rollback NixOS using nixos-rebuild";
          environment =
            config.nix.envVars
            // {
              HOME = "/root";
            }
            // config.networking.proxy.envVars;
          # TODO figure out how to get dependencies list reliably
          path = [
            pkgs.coreutils
            pkgs.gnutar
            pkgs.xz.bin
            pkgs.gzip
            pkgs.gitMinimal
            config.nix.package.out
          ];
          serviceConfig = {
            User = "root";
            WorkingDirectory = "/etc/nixos";
            ExecStart = ''
              ${nixos-rebuild} switch --rollback --flake .#${config-id}
            '';
            KillMode = "mixed";
            SendSIGKILL = "no";
            StandardOutput = "journal";
            StandardError = "journal";
          };
          restartIfChanged = false;
          unitConfig.X-StopOnRemoval = false;
        };
      };
      slices = {
        "selfprivacy_api" = {
          name = "selfprivacy_api.slice";
          description = "Slice for SelfPrivacy API services";
        };
      };
    };

    services.dovecot2.settings."passdb pam" = {
      failure_show_msg = false;
      mechanisms_filter = [ "plain" "login" ];
      service_name = "selfprivacymail";
    };

    security.pam.services.selfprivacymail.text = ''
      auth required ${pam-email-selfprivacy}/lib/libpam_email_selfprivacy.so port=5050
      account required pam_permit.so
    '';

    selfprivacy.auth.clients."${oauth-client-id}" = {
      displayName = "SelfPrivacy Self-Service Portal";
      subdomain = cfg.subdomain;
      isTokenNeeded = true;
      originLanding = "https://api.${domain}/";
      originUrl = oauth-redirect-uri;
      clientSystemdUnits = [ "${oauth-client-id}.service" ];
      enablePkce = true;
      linuxUserOfClient = unix-user;
      linuxGroupOfClient = unix-user;
      scopeMaps."idm_all_persons" = [
        "email"
        "groups"
        "openid"
        "profile"
      ];
    };

  };
}
