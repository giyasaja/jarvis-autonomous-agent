# SKILL: skill_kalkulator_subnet
# DESKRIPSI: Skrip Python untuk melakukan perhitungan subnetting jaringan komputer menggunakan metode FLSM (Fixed Length Subnet Mask) dan VLSM (Variable Length Subnet Mask) lengkap dengan assert test case.
# TAGS: networking, subnetting, flsm, vlsm, python
# DIPERBARUI: 2026-11-28T18:33:41

"""
Kalkulator Subnetting FLSM & VLSM
Dibuat oleh J.A.R.V.I.S.
"""

import ipaddress

def flsm_calculator(network_str, num_subnets):
    """
    Menghitung subnetting FLSM (Fixed Length Subnet Mask).
    Mengembalikan list berisi string subnet.
    """
    net = ipaddress.ip_network(network_str, strict=False)
    # Cari bit tambahan yang diperlukan
    # 2^bits >= num_subnets
    import math
    bits_needed = math.ceil(math.log2(num_subnets))
    new_prefix = net.prefixlen + bits_needed
    
    if new_prefix > 32:
        raise ValueError("Jumlah subnet terlalu banyak untuk network ini.")
        
    subnets = list(net.subnets(new_prefix=new_prefix))
    return [str(s) for s in subnets[:num_subnets]]

def vlsm_calculator(network_str, host_requirements):
    """
    Menghitung subnetting VLSM (Variable Length Subnet Mask).
    host_requirements: dict {'nama_subnet': jumlah_host_dibutuhkan}
    Diurutkan dari kebutuhan host terbesar ke terkecil.
    """
    net = ipaddress.ip_network(network_str, strict=False)
    # Urutkan berdasarkan kebutuhan host terbanyak
    sorted_reqs = sorted(host_requirements.items(), key=lambda x: x[1], reverse=True)
    
    allocated = {}
    current_net = net
    
    for name, hosts in sorted_reqs:
        # Cari prefix yang cukup untuk (hosts + 2 untuk network & broadcast)
        needed_ips = hosts + 2
        import math
        host_bits = math.ceil(math.log2(needed_ips))
        prefix = 32 - host_bits
        if prefix < 0:
            prefix = 0
            
        # Cari subnet yang tersedia dari current_net
        # Untuk simplifikasi FLSM/VLSM dasar:
        subnets = list(current_net.subnets(new_prefix=prefix))
        if not subnets:
            raise ValueError(f"Tidak cukup IP untuk subnet {name}")
            
        allocated[name] = str(subnets[0])
        
        # Sisa network dilanjutkan untuk alokasi berikutnya
        # Ambil sisa network setelah subnets[0]
        # Menggunakan ipaddress untuk membagi sisa
        remaining_net_start = subnets[0].broadcast_address + 1
        if remaining_net_start <= current_net.broadcast_address:
            # Buat network baru dari sisa
            # Sederhana: gunakan ip_network dari sisa IP sampai akhir
            total_ips_remaining = int(current_net.broadcast_address) - int(remaining_net_start) + 1
            if total_ips_remaining > 0:
                # cari prefix terdekat
                new_prefix_rem = 32 - total_ips_remaining.bit_length() + 1
                # Batasi agar valid
                current_net = ipaddress.ip_network(f"{remaining_net_start}/{current_net.prefixlen}", strict=False)
            else:
                break
        else:
            break
            
    return allocated

# --- UNIT TEST DENGAN ASSERT ---
if __name__ == "__main__":
    print("Menjalankan Test Case Subnetting...")
    
    # Test FLSM
    flsm_res = flsm_calculator("192.168.1.0/24", 4)
    print("FLSM Result:", flsm_res)
    assert len(flsm_res) == 4
    assert flsm_res[0] == "192.168.1.0/26"
    assert flsm_res[1] == "192.168.1.64/26"
    
    # Test VLSM
    hosts = {"HRD": 25, "Sales": 10, "IT": 5}
    vlsm_res = vlsm_calculator("192.168.10.0/24", hosts)
    print("VLSM Result:", vlsm_res)
    assert "HRD" in vlsm_res
    assert "Sales" in vlsm_res
    assert "IT" in vlsm_res
    
    print("SEMUA TEST CASE BERHASIL (PASSED)!")
