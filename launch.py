import os
import sys
import time
import oci

INSTANCE_NAME = "n8n_automation_server"
BOOT_VOLUME_GB = 50  # Expandable to 200 GB later; leaves 150 GB free
SHAPES_TO_TRY = [(1.0, 6.0)]  # Change to [(2.0, 12.0), (1.0, 6.0)] to try 2/12 first
RUN_DURATION_SECONDS = 12 * 60  # Stop cleanly before the next 15-min cron run

config = {
    "user": os.environ["OCI_USER"].strip(),
    "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
    "tenancy": os.environ["OCI_TENANCY"].strip(),
    "region": os.environ["OCI_REGION"].strip(),
    "key_content": os.environ["OCI_KEY_CONTENT"].strip(),
}
print("user:", config["user"][:14])
print("tenancy:", config["tenancy"][:17])
print("fingerprint pairs:", len(config["fingerprint"].split(":")))
oci.config.validate_config(config)
compartment_id = config["tenancy"]
ssh_key = os.environ["SSH_PUBLIC_KEY"].strip()

compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)
identity = oci.identity.IdentityClient(config)

# 1. Stop immediately if ANY active A1.Flex instance already exists
existing = compute.list_instances(compartment_id).data
active_a1 = [
    i for i in existing
    if i.shape == "VM.Standard.A1.Flex"
    and i.lifecycle_state not in ("TERMINATED", "TERMINATING")
]
if active_a1:
    print(f"SUCCESS: Active A1.Flex instance '{active_a1[0].display_name}' already exists (State: {active_a1[0].lifecycle_state}).")
    print("Go to GitHub Actions -> OCI ARM Retry -> click '...' -> Disable workflow.")
    print("Remember to delete your OCI API key and GitHub secrets.")
    sys.exit(0)

# 2. Discover AD, public subnet, and latest Ubuntu 24.04 ARM image
ad = identity.list_availability_domains(compartment_id).data[0].name
subnets = network.list_subnets(compartment_id).data
public_subnets = [s for s in subnets if not s.prohibit_public_ip_on_vnic]
if not public_subnets:
    raise RuntimeError("No public subnet found. Run the VCN Wizard with Internet Connectivity first.")
subnet_id = public_subnets[0].id

images = compute.list_images(
    compartment_id,
    operating_system="Canonical Ubuntu",
    operating_system_version="24.04",
    shape="VM.Standard.A1.Flex",
    sort_by="TIMECREATED",
    sort_order="DESC",
).data
if not images:
    raise RuntimeError("No Ubuntu 24.04 ARM image found.")
image_id = images[0].id

print(f"Targeting AD: {ad} | Subnet: {public_subnets[0].display_name} | Image: {images[0].display_name}")

# 3. Retry loop
start_time = time.time()
attempt = 0

while time.time() - start_time < RUN_DURATION_SECONDS:
    attempt += 1
    for ocpus, mem_gb in SHAPES_TO_TRY:
        try:
            details = oci.core.models.LaunchInstanceDetails(
                availability_domain=ad,
                compartment_id=compartment_id,
                display_name=INSTANCE_NAME,
                shape="VM.Standard.A1.Flex",
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus, memory_in_gbs=mem_gb
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=subnet_id, assign_public_ip=True
                ),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=image_id, boot_volume_size_in_gbs=BOOT_VOLUME_GB
                ),
                metadata={"ssh_authorized_keys": ssh_key},
            )
            resp = compute.launch_instance(details)
            print(f"CREATED! Instance OCID: {resp.data.id} ({ocpus} OCPU / {mem_gb} GB)")
            print("Next: Disable this workflow, delete your OCI API key, and delete the GitHub secrets.")
            sys.exit(0)
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                print(f"[Attempt {attempt}] Rate limited (429). Sleeping 180s...")
                time.sleep(180)
                break
            elif "capacity" in (e.message or "").lower() or e.status == 500:
                print(f"[Attempt {attempt}] Out of capacity for {ocpus} OCPU / {mem_gb} GB.")
                time.sleep(3)
            else:
                print(f"[Attempt {attempt}] Unexpected OCI error: {e.status} - {e.message}")
                sys.exit(1)
        except Exception as e:
            print(f"[Attempt {attempt}] Network/transient error: {e}. Retrying after sleep...")
            break

    if time.time() - start_time < RUN_DURATION_SECONDS:
        time.sleep(60)

print("Cycle finished without capacity. Next scheduled run will retry.")
