import os
import pathlib
import sys
import time
import oci

key_path = pathlib.Path("/tmp/oci_api_key.pem")
key_path.write_text(os.environ["OCI_KEY_PEM"].strip() + "\n", encoding="utf-8")
key_path.chmod(0o600)

config = {
    "user": os.environ["OCI_USER_OCID"].strip(),
    "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
    "tenancy": os.environ["OCI_TENANCY_OCID"].strip(),
    "region": os.environ.get("OCI_REGION", "eu-frankfurt-1").strip(),
    "key_file": str(key_path),
}
oci.config.validate_config(config)

compartment_id = config["tenancy"]
ssh_pub_key = os.environ["OCI_SSH_PUBKEY"].strip()

identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)

existing = [
    i for i in compute.list_instances(compartment_id=compartment_id).data
    if i.display_name == "bridging-staging" and i.lifecycle_state not in ("TERMINATED", "TERMINATING")
]
if existing:
    inst = existing[0]
    vnic_atts = compute.list_vnic_attachments(compartment_id=compartment_id, instance_id=inst.id).data
    pub_ip = None
    if vnic_atts:
        pub_ip = network.get_vnic(vnic_atts[0].vnic_id).data.public_ip
    print(f"ALREADY EXISTS: {inst.id} ({inst.lifecycle_state}) Public IP: {pub_ip}")
    sys.exit(0)

ads = [ad.name for ad in identity.list_availability_domains(compartment_id).data]

vcns = [v for v in network.list_vcns(compartment_id=compartment_id).data if v.lifecycle_state == "AVAILABLE"]
vcn = vcns[0] if vcns else network.create_vcn(
    oci.core.models.CreateVcnDetails(
        cidr_block="10.0.0.0/16",
        compartment_id=compartment_id,
        display_name="bridging-vcn",
        dns_label="bridgingvcn",
    )
).data

igws = network.list_internet_gateways(compartment_id=compartment_id, vcn_id=vcn.id).data
igw = igws[0] if igws else network.create_internet_gateway(
    oci.core.models.CreateInternetGatewayDetails(
        compartment_id=compartment_id,
        vcn_id=vcn.id,
        is_enabled=True,
        display_name="bridging-igw",
    )
).data

rt = network.list_route_tables(compartment_id=compartment_id, vcn_id=vcn.id).data[0]
if not any(r.destination == "0.0.0.0/0" for r in (rt.route_rules or [])):
    network.update_route_table(
        rt.id,
        oci.core.models.UpdateRouteTableDetails(
            route_rules=[oci.core.models.RouteRule(destination="0.0.0.0/0", network_entity_id=igw.id)]
        ),
    )

sl = network.list_security_lists(compartment_id=compartment_id, vcn_id=vcn.id).data[0]
existing_ports = {
    r.tcp_options.destination_port_range.min
    for r in (sl.ingress_security_rules or [])
    if r.protocol == "6" and r.tcp_options and r.tcp_options.destination_port_range
}
needed_rules = list(sl.ingress_security_rules or [])
for port in (22, 80, 443):
    if port not in existing_ports:
        needed_rules.append(
            oci.core.models.IngressSecurityRule(
                protocol="6",
                source="0.0.0.0/0",
                tcp_options=oci.core.models.TcpOptions(
                    destination_port_range=oci.core.models.PortRange(min=port, max=port)
                ),
            )
        )
network.update_security_list(
    sl.id,
    oci.core.models.UpdateSecurityListDetails(
        ingress_security_rules=needed_rules,
        egress_security_rules=sl.egress_security_rules,
    ),
)

subnets = [s for s in network.list_subnets(compartment_id=compartment_id, vcn_id=vcn.id).data if not s.prohibit_public_ip_on_vnic]
subnet = subnets[0] if subnets else network.create_subnet(
    oci.core.models.CreateSubnetDetails(
        cidr_block="10.0.0.0/24",
        compartment_id=compartment_id,
        vcn_id=vcn.id,
        display_name="bridging-public-subnet",
        dns_label="publicsub",
        prohibit_public_ip_on_vnic=False,
    )
).data

images = compute.list_images(
    compartment_id=compartment_id,
    operating_system="Canonical Ubuntu",
    operating_system_version="24.04 Minimal aarch64",
    shape="VM.Standard.A1.Flex",
    sort_by="TIMECREATED",
    sort_order="DESC",
).data
image = images[0]

for round_num in range(1, 5):
    for ad in ads:
        try:
            resp = compute.launch_instance(
                oci.core.models.LaunchInstanceDetails(
                    availability_domain=ad,
                    compartment_id=compartment_id,
                    display_name="bridging-staging",
                    shape="VM.Standard.A1.Flex",
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2.0, memory_in_gbs=12.0),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        image_id=image.id,
                        boot_volume_size_in_gbs=100,
                    ),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=subnet.id,
                        assign_public_ip=True,
                    ),
                    metadata={"ssh_authorized_keys": ssh_pub_key},
                )
            )
            inst = resp.data
            print(f"SUCCESS! Launched in {ad}: {inst.id}")
            for _ in range(24):
                cur = compute.get_instance(inst.id).data
                if cur.lifecycle_state == "RUNNING":
                    vnic_atts = compute.list_vnic_attachments(compartment_id=compartment_id, instance_id=inst.id).data
                    if vnic_atts:
                        vnic = network.get_vnic(vnic_atts[0].vnic_id).data
                        print(f"RUNNING! Public IP: {vnic.public_ip}")
                        pathlib.Path("/tmp/vm_ready.txt").write_text(
                            f"Instance ID: {inst.id}\nAD: {ad}\nPublic IP: {vnic.public_ip}\n",
                            encoding="utf-8",
                        )
                    sys.exit(0)
                time.sleep(5)
            sys.exit(0)
        except oci.exceptions.ServiceError as e:
            print(f"[Round {round_num}] {ad}: {e.status} {e.code} - {e.message}")
            if e.status == 429:
                time.sleep(25)
        time.sleep(6)
    if round_num < 4:
        time.sleep(45)

print("No capacity in this 5-min window; will retry automatically on next schedule.")
